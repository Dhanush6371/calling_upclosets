from __future__ import annotations
import os
import asyncio
import random
import time
import logging
from typing import List, Dict, Any
from dotenv import load_dotenv
from datetime import datetime, timedelta
import re

from livekit import agents
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    WorkerOptions,
    RoomInputOptions,
    function_tool,
)
from livekit.plugins import google, noise_cancellation

# --- Local imports
from db import DatabaseDriver
from prompts import AGENT_INSTRUCTION, SESSION_INSTRUCTION

# --- Load environment variables
load_dotenv()

# --- Logger
log = logging.getLogger("realtime_upclosets_agent")
log.setLevel(logging.INFO)

# --- Database
db_driver = DatabaseDriver()

# ------------------------------------------------------------
# 📅 DATE CONVERSION UTILITIES
# ------------------------------------------------------------

def convert_relative_date_to_exact_date(date_str: str) -> str:
    """
    Convert relative date expressions to exact dates.
    
    Examples:
    - "tomorrow" -> "2024-01-15"
    - "day after tomorrow" -> "2024-01-16" 
    - "next monday" -> "2024-01-15"
    - "next tuesday" -> "2024-01-16"
    - "next week" -> "2024-01-15" (next Monday)
    """
    if not date_str:
        return date_str
    
    # Convert to lowercase for easier matching
    date_lower = date_str.lower().strip()
    
    # Get current date
    today = datetime.now()
    
    # Handle "tomorrow"
    if date_lower in ["tomorrow", "tom"]:
        tomorrow = today + timedelta(days=1)
        return tomorrow.strftime("%Y-%m-%d")
    
    # Handle "day after tomorrow"
    if date_lower in ["day after tomorrow", "day after", "day after tom"]:
        day_after_tomorrow = today + timedelta(days=2)
        return day_after_tomorrow.strftime("%Y-%m-%d")
    
    # Handle "next [day of week]"
    days_of_week = {
        'monday': 0, 'mon': 0,
        'tuesday': 1, 'tue': 1, 'tues': 1,
        'wednesday': 2, 'wed': 2,
        'thursday': 3, 'thu': 3, 'thur': 3, 'thurs': 3,
        'friday': 4, 'fri': 4,
        'saturday': 5, 'sat': 5,
        'sunday': 6, 'sun': 6
    }
    
    # Check for "next [day]" pattern
    for day_name, day_num in days_of_week.items():
        if f"next {day_name}" in date_lower or f"next {day_name[:3]}" in date_lower:
            # Calculate days until next occurrence of that day
            days_ahead = day_num - today.weekday()
            if days_ahead <= 0:  # Target day already happened this week
                days_ahead += 7
            next_day = today + timedelta(days=days_ahead)
            return next_day.strftime("%Y-%m-%d")
    
    # Handle "next week" (assume next Monday)
    if date_lower in ["next week", "next wk"]:
        days_until_monday = (7 - today.weekday()) % 7
        if days_until_monday == 0:  # Today is Monday
            days_until_monday = 7
        next_monday = today + timedelta(days=days_until_monday)
        return next_monday.strftime("%Y-%m-%d")
    
    # Handle "this [day]" (if it's in the future)
    for day_name, day_num in days_of_week.items():
        if f"this {day_name}" in date_lower or f"this {day_name[:3]}" in date_lower:
            days_ahead = day_num - today.weekday()
            if days_ahead >= 0:  # Day is this week and hasn't passed
                this_day = today + timedelta(days=days_ahead)
                return this_day.strftime("%Y-%m-%d")
            else:  # Day already passed this week, get next week's occurrence
                days_ahead += 7
                next_week_day = today + timedelta(days=days_ahead)
                return next_week_day.strftime("%Y-%m-%d")
    
    # If no pattern matches, return the original string
    # (might be an already formatted date like "2024-01-15")
    return date_str

# ------------------------------------------------------------
# 🧩 FUNCTION TOOLS
# ------------------------------------------------------------
# Global variables to store the current agent instance and job context
# NOTE: These are problematic for multiple concurrent calls - each call should manage its own state
current_agent = None
current_job_context = None

# Create a function that can be used as a tool with proper agent context
def schedule_consultation_tool_factory(agent_instance):
    """Factory function to create a schedule_consultation tool bound to a specific agent instance"""
    
    @function_tool()
    async def schedule_consultation(closet_type: str = None, number_of_spaces: int = None, phone: str = None, name: str = None, address: str = None, zip_code: str = None, preferred_date: str = None, preferred_time: str = None):
        """Schedule a free consultation appointment for closet design. Phone number is automatically detected from the call."""
        
        # Check if a consultation has already been scheduled in this call
        if agent_instance and agent_instance.consultation_scheduled:
            log.warning("⚠️ Consultation already scheduled in this call, preventing multiple bookings")
            return "I'm sorry, but I can only schedule one consultation per call. Your previous appointment has already been confirmed. Thank you for choosing Up Closets of NOVA!"
        
        log.info(f"Scheduling consultation - closet type: {closet_type}, spaces: {number_of_spaces}")
        log.info(f"🔍 Received phone parameter: {phone}")
        log.info(f"🔍 Phone parameter type: {type(phone)}")
        log.info(f"🔍 Phone parameter is None: {phone is None}")
        log.info(f"🔍 Phone parameter == 'unknown': {phone == 'unknown'}")
        
        # Try to get phone from agent instance if available
        if agent_instance and agent_instance.caller_phone:
            log.info(f"🔍 Found agent caller phone: {agent_instance.caller_phone}")
            if not phone or phone == "unknown":
                phone = agent_instance.caller_phone
                log.info(f"🔍 Using agent caller phone: {phone}")
        
        try:
            # NEVER use "unknown" - always use a proper fallback
            import time
            if not phone or phone == "unknown":
                final_phone = f"call_{int(time.time())}"
                log.info(f"Using timestamp-based fallback phone number: {final_phone}")
            else:
                final_phone = phone
                log.info(f"Using provided phone number: {final_phone}")
            
            # Convert relative date to exact date if needed
            exact_date = preferred_date
            if preferred_date:
                exact_date = convert_relative_date_to_exact_date(preferred_date)
                if exact_date != preferred_date:
                    log.info(f"📅 Converted relative date '{preferred_date}' to exact date '{exact_date}'")
            
            log.info(f"🔍 Final phone number being passed to database: {final_phone}")
            log.info(f"📅 Date being passed to database: {exact_date}")
            result = db_driver.schedule_consultation(
                phone=final_phone, 
                closet_type=closet_type, 
                number_of_spaces=number_of_spaces, 
                name=name, 
                address=address, 
                zip_code=zip_code,
                preferred_date=exact_date,
                preferred_time=preferred_time
            )
            log.info(f"🔍 Database schedule_consultation result: {result}")
            
            # Schedule automatic call termination after successful consultation booking
            if result:
                # Mark that a consultation has been scheduled to prevent multiple bookings
                if agent_instance:
                    agent_instance.consultation_scheduled = True
                    log.info("🔧 Consultation scheduled flag set to True - preventing multiple bookings")
                
                log.info("🔧 Scheduling automatic call termination...")
                import asyncio
                if agent_instance:
                    # Don't start termination immediately - let the agent speak the confirmation first
                    asyncio.create_task(agent_instance._terminate_call_after_delay())
                    
                    # Also try immediate termination as backup
                    asyncio.create_task(agent_instance._immediate_termination_backup())
            
            return "✅ Consultation scheduled successfully! Your free consultation appointment has been confirmed and saved to our system. Lakshmi will contact you shortly to confirm the details. Thank you for choosing Up Closets of NOVA!"
        except Exception as e:
            log.error(f"Consultation scheduling failed: {e}")
            return "Sorry, there was an error scheduling your consultation. Please try again."
    
    return schedule_consultation


# Removed knowledge base tool; all answers come from embedded menu in prompts


# ------------------------------------------------------------
# 🧠 AGENT CLASS
# ------------------------------------------------------------
class UpClosetsAgent(Agent):
    def __init__(self, job_context=None):
        # Combine high-level agent rules with the full embedded instructions so the model sees it
        combined_instructions = f"{AGENT_INSTRUCTION}\n\n{SESSION_INSTRUCTION}"
        
        # Create a bound schedule_consultation tool for this specific agent instance
        schedule_consultation_tool = schedule_consultation_tool_factory(self)
        
        super().__init__(
            instructions=combined_instructions,
            tools=[schedule_consultation_tool],
        )
        self.current_session = None
        self.caller_phone = None
        self.room_context = None
        self.phone_extraction_attempts = 0
        self.termination_started = False  # Flag to prevent processing after termination
        self.consultation_scheduled = False  # Flag to prevent multiple consultations in a single call
        self.job_context = job_context  # Store job context per agent instance
        log.info("🔧 UpClosetsAgent initialized with job context")
        
        # Set global agent reference for backward compatibility (but this is problematic)
        global current_agent
        current_agent = self
        log.info("🔧 Global current_agent set (NOTE: This can cause issues with multiple calls)")

    async def _execute_tool(self, tool_call, session):
        """Override tool execution to inject caller phone number for schedule_consultation"""
        log.info("🔧 ===== _execute_tool METHOD CALLED =====")
        log.info(f"🔧 _execute_tool called with function: {tool_call.function.name}")
        log.info(f"🔧 Tool call type: {type(tool_call)}")
        log.info(f"🔧 Tool call function: {tool_call.function}")
        log.info(f"🔧 Tool call arguments: {tool_call.function.arguments}")
        log.info(f"🔧 Current caller_phone: {self.caller_phone}")
        
        if tool_call.function.name == "schedule_consultation":
            log.info("🔧 Processing schedule_consultation tool call")
            # Final attempt to extract phone number before consultation scheduling
            if (not self.caller_phone or self.caller_phone == "extracted_failed") and self.phone_extraction_attempts < 10:
                log.info("🔄 Final attempt: trying phone extraction before consultation scheduling...")
                if hasattr(session, 'room') and session.room:
                    phone = await self._extract_phone_from_room(session.room)
                    if phone:
                        self.caller_phone = phone
                        log.info(f"📞 Final attempt successful: extracted phone number: {phone}")
            
            # Get the caller phone number from agent instance
            caller_phone = self.caller_phone
            log.info(f"🔍 Agent caller phone: {caller_phone}")
            log.info(f"🔍 Caller phone type: {type(caller_phone)}")
            log.info(f"🔍 Caller phone is None: {caller_phone is None}")
            log.info(f"🔍 Caller phone == 'extracted_failed': {caller_phone == 'extracted_failed'}")
            log.info(f"🔍 Caller phone == 'unknown': {caller_phone == 'unknown'}")
            
            # Parse the arguments
            import json
            args = json.loads(tool_call.function.arguments)
            log.info(f"🔍 Original tool call arguments: {args}")
            
            # NEVER allow "unknown" - always use a proper phone number
            import time
            
            if caller_phone and caller_phone != "extracted_failed" and caller_phone != "unknown":
                args["phone"] = caller_phone
                args["caller_phone"] = caller_phone
                log.info(f"🔄 Set phone number to extracted caller number: '{caller_phone}'")
                log.info(f"🔄 Updated args: {args}")
            else:
                # Use a timestamp-based fallback to avoid "unknown"
                fallback_phone = f"call_{int(time.time())}"
                args["phone"] = fallback_phone
                args["caller_phone"] = "extraction_failed" if caller_phone == "extracted_failed" else "fallback"
                log.info(f"🔄 Set fallback phone number: '{fallback_phone}'")
                log.info(f"🔄 Updated args: {args}")
            
            # Ensure we never have "unknown" in the phone field
            if args.get("phone") == "unknown":
                fallback_phone = f"call_{int(time.time())}"
                args["phone"] = fallback_phone
                log.info(f"🔄 Replaced 'unknown' with fallback phone number: '{fallback_phone}'")
                log.info(f"🔄 Final args: {args}")
            
            # Update the tool call arguments
            tool_call.function.arguments = json.dumps(args)
            log.info(f"🔍 Final tool call arguments JSON: {tool_call.function.arguments}")
        
        # Call the parent method to execute the tool
        log.info(f"🔧 Calling parent _execute_tool method")
        result = await super()._execute_tool(tool_call, session)
        log.info(f"🔧 Parent _execute_tool result: {result}")
        return result

    async def on_tool_call(self, tool_call, session):
        """Override tool call handling"""
        log.info("🔧 ===== on_tool_call METHOD CALLED =====")
        log.info(f"🔧 on_tool_call: {tool_call.function.name}")
        log.info(f"🔧 Current caller_phone: {self.caller_phone}")
        return await super().on_tool_call(tool_call, session)

    async def on_disconnect(self, session):
        """Handle session disconnection"""
        log.info("🔧 Session disconnected")
        self.current_session = None
        return await super().on_disconnect(session)

    async def on_message(self, message, session):
        # Check if termination has started - if so, don't process new messages
        if self.termination_started:
            log.info("🔧 Termination started, ignoring new messages")
            return "The call is ending. Thank you for choosing Up Closets of NOVA!"
        
        # Try phone extraction on first message if we still don't have it
        if (not self.caller_phone or self.caller_phone == "extracted_failed") and self.phone_extraction_attempts < 5:
            log.info("🔄 First message received, attempting phone extraction...")
            if hasattr(session, 'room') and session.room:
                phone = await self._extract_phone_from_room(session.room)
                if phone:
                    self.caller_phone = phone
                    log.info(f"📞 Successfully extracted phone number on first message: {phone}")
        
        start_time = time.time()
        log.info("🚀 Processing message immediately (no artificial delays)")

        try:
            response = await asyncio.wait_for(
                super().on_message(message, session),
                timeout=3.0
            )
            elapsed = time.time() - start_time
            log.info(f"✅ Responded after {elapsed:.2f}s total delay.")
            return response
        except asyncio.TimeoutError:
            return self._get_smart_fallback_response(message.content or "")
        except Exception as e:
            log.error(f"⚠️ Error processing message: {e}")
            elapsed = time.time() - start_time
            log.info(f"⚠️ Error after {elapsed:.2f}s - using fallback response")
            return self._get_smart_fallback_response(message.content or "")

    def _get_smart_fallback_response(self, user_message: str) -> str:
        """Generate smart fallback responses when API fails"""
        user_message_lower = user_message.lower()
        
        # Check for consultation-related keywords
        if any(word in user_message_lower for word in ['closet', 'design', 'consultation', 'appointment', 'schedule', 'book']):
            return "I can help you schedule a free consultation! What type of closet are you looking to design?"
        
        # Check for greeting
        if any(word in user_message_lower for word in ['hello', 'hi', 'hey', 'good morning', 'good afternoon', 'good evening']):
            return "Hello! Welcome to Up Closets of NOVA. How can I help you today?"
        
        # Check for closet type inquiry
        if any(word in user_message_lower for word in ['master closet', 'reach-in', 'walk-in', 'pantry', 'laundry']):
            return "We design all types of closets including master closets, reach-in closets, walk-in closets, and pantry storage. What type of space are you looking to design?"
        
        # Check for pricing inquiry
        if any(word in user_message_lower for word in ['price', 'cost', 'how much', 'quote', 'estimate']):
            return "Our consultation is completely free! We'll provide a detailed quote after measuring your space and discussing your needs."
        
        # Default response
        return "I'm here to help you schedule your free closet consultation. What type of closet are you looking to design?"

    async def on_start(self, session: AgentSession):
        """
        Called automatically when the agent session starts.
        Triggers a natural, multilingual greeting.
        """
        
        # Store session reference for use in function tools
        self.current_session = session
        log.info(f"🔧 on_start: Current caller_phone: {self.caller_phone}")
        await asyncio.sleep(0.5)  # Minimal delay for faster greeting

        # Try to extract phone number again if we didn't get it initially
        if not self.caller_phone or self.caller_phone == "extracted_failed":
            log.info("🔄 Attempting phone extraction during session start...")
            await self._try_extract_phone_again(session)
            
            # If still no phone, try with longer delays
            if not self.caller_phone or self.caller_phone == "extracted_failed":
                log.info("🔄 Phone extraction still failed, trying with longer delays...")
                for attempt in range(5):  # Increased attempts
                    await asyncio.sleep(2.0 + (attempt * 1.0))  # Increasing delays
                    if hasattr(session, 'room') and session.room:
                        phone = await self._extract_phone_from_room(session.room)
                        if phone:
                            self.caller_phone = phone
                            log.info(f"📞 Successfully extracted phone number on attempt {attempt + 1}: {phone}")
                            break
                    log.info(f"🔄 Phone extraction attempt {attempt + 1} failed, retrying...")
                
                # Final attempt: try to extract from session context
                if not self.caller_phone or self.caller_phone == "extracted_failed":
                    log.info("🔄 Final attempt: trying to extract from session context...")
                    await self._extract_phone_from_session_context(session)

        # --- Context-aware greeting ---
        hour = datetime.now().hour
        time_context = (
            "morning" if hour < 12 else
            "afternoon" if hour < 18 else
            "evening"
        )

        log.info("🎤 Generating natural greeting...")

        # Check if we can reach the API first
        api_available = await self._check_api_availability(session)
        
        if api_available:
            # Single simple greeting strategy
            greeting_strategies = [
                "Say: Hi! Thank you for calling Up Closets of NOVA. This is Sarah — how can I help you today?"
            ]
            
            greeting_success = False
            for i, greeting_instruction in enumerate(greeting_strategies):
                try:
                    log.info(f"🎤 Trying greeting strategy {i + 1}")
                    await asyncio.wait_for(
                        session.generate_reply(instructions=greeting_instruction),
                        timeout=1.0  # Ultra-short timeout
                    )
                    log.info(f"✅ Greeting strategy {i + 1} successful")
                    greeting_success = True
                    break
                except asyncio.TimeoutError:
                    log.warning(f"⚠️ Greeting strategy {i + 1} timed out")
                    continue
                except Exception as e:
                    log.warning(f"⚠️ Greeting strategy {i + 1} failed: {e}")
                    continue
            
            if not greeting_success:
                log.warning("⚠️ All greeting strategies failed, API may be unavailable")
        else:
            log.warning("⚠️ API appears to be unavailable, skipping greeting")
        
        # Always log that we're ready to schedule consultations
        log.info("🎤 Agent is ready to schedule consultations")

    async def _check_api_availability(self, session):
        """Check if the Google Gemini API is available and responsive"""
        try:
            log.info("🔍 Checking API availability...")
            # Try a very simple test message with a short timeout
            await asyncio.wait_for(
                session.generate_reply(instructions="Say: Test"),
                timeout=0.5  # Ultra-short timeout for availability check
            )
            log.info("✅ API is available and responsive")
            return True
        except asyncio.TimeoutError:
            log.warning("⚠️ API availability check timed out - API may be slow or unavailable")
            return False
        except Exception as e:
            log.warning(f"⚠️ API availability check failed: {e}")
            return False

    async def _try_extract_phone_again(self, session):
        """Try to extract phone number again during session start"""
        try:
            if hasattr(session, 'room') and session.room:
                participants = session.room.remote_participants
                log.info(f"🔄 Retry: Room participants: {list(participants.keys())}")
                
                for participant_id, participant in participants.items():
                    log.info(f"🔄 Retry: Processing participant: {participant_id}")
                    
                    # Extract phone number from participant ID (format: sip_+919182367798)
                    if participant_id.startswith('sip_'):
                        phone_from_id = participant_id.replace('sip_', '')
                        if phone_from_id.startswith('+'):
                            self.caller_phone = phone_from_id
                            log.info(f"📞 Retry: Extracted phone number from participant ID: {phone_from_id}")
                            return
        except Exception as e:
            log.error(f"⚠️ Retry phone extraction failed: {e}")

    async def _extract_phone_from_room(self, room):
        """Extract phone number from room participants with detailed logging"""
        if not room:
            log.warning("🔄 No room available for phone extraction")
            return None
            
        self.phone_extraction_attempts += 1
        log.info(f"🔄 Phone extraction attempt #{self.phone_extraction_attempts}")
        
        try:
            # Log all available room attributes for debugging
            log.info(f"🔄 Room type: {type(room)}")
            log.info(f"🔄 Room attributes: {dir(room)}")
            
            # First, try to get phone number from room name if available
            if hasattr(room, 'name') and room.name:
                log.info(f"🔄 Room name: {room.name}")
                if 'sip_' in room.name:
                    # Extract phone from room name if it contains sip_ prefix
                    import re
                    phone_match = re.search(r'sip_(\+\d+)', room.name)
                    if phone_match:
                        phone = phone_match.group(1)
                        log.info(f"📞 Extracted phone number from room name: {phone}")
                        return phone
            
            # Try to get room SID or other identifiers
            if hasattr(room, 'sid'):
                log.info(f"🔄 Room SID: {room.sid}")
            if hasattr(room, 'name'):
                log.info(f"🔄 Room name: {room.name}")
            
            participants = room.remote_participants
            log.info(f"🔄 Room participants: {list(participants.keys())}")
            log.info(f"🔄 Participants type: {type(participants)}")
            
            if not participants:
                log.info(f"🔄 No participants found in room yet")
                return None
            
            for participant_id, participant in participants.items():
                log.info(f"🔄 Processing participant: {participant_id}")
                log.info(f"🔄 Participant type: {type(participant)}")
                log.info(f"🔄 Participant attributes: {dir(participant)}")
                
                # Try to get participant kind
                if hasattr(participant, 'kind'):
                    log.info(f"🔄 Participant kind: {participant.kind}")
                
                # Try to get participant attributes
                if hasattr(participant, 'attributes'):
                    log.info(f"🔄 Participant attributes: {participant.attributes}")
                    if participant.attributes:
                        for key, value in participant.attributes.items():
                            log.info(f"🔄 Attribute {key}: {value}")
                
                # Try to get participant metadata
                if hasattr(participant, 'metadata'):
                    log.info(f"🔄 Participant metadata: {participant.metadata}")
                    if participant.metadata:
                        for key, value in participant.metadata.items():
                            log.info(f"🔄 Metadata {key}: {value}")
                
                # Extract phone number from participant ID (format: sip_+919182367798)
                if participant_id.startswith('sip_'):
                    phone_from_id = participant_id.replace('sip_', '')
                    if phone_from_id.startswith('+'):
                        log.info(f"📞 Extracted phone number from participant ID: {phone_from_id}")
                        return phone_from_id
                
                # Check if participant has SIP attributes
                if hasattr(participant, 'attributes') and participant.attributes:
                    sip_phone = participant.attributes.get('sip.phoneNumber')
                    if sip_phone:
                        log.info(f"📞 Extracted phone number from SIP attributes: {sip_phone}")
                        return sip_phone
                
                # Alternative: check participant metadata
                if hasattr(participant, 'metadata') and participant.metadata:
                    phone_metadata = participant.metadata.get('phoneNumber') or participant.metadata.get('from')
                    if phone_metadata:
                        log.info(f"📞 Extracted phone number from metadata: {phone_metadata}")
                        return phone_metadata
                        
        except Exception as e:
            log.error(f"⚠️ Phone extraction attempt #{self.phone_extraction_attempts} failed: {e}")
            import traceback
            log.error(f"⚠️ Traceback: {traceback.format_exc()}")
        
        return None

    async def _extract_phone_from_session_context(self, session):
        """Try to extract phone number from session context and other sources"""
        try:
            log.info("🔄 Extracting phone from session context...")
            
            # Try to get phone from session attributes
            if hasattr(session, 'attributes') and session.attributes:
                log.info(f"🔄 Session attributes: {session.attributes}")
                for key, value in session.attributes.items():
                    log.info(f"🔄 Session attribute {key}: {value}")
                    if 'phone' in key.lower() or 'sip' in key.lower():
                        if isinstance(value, str) and '+' in value:
                            self.caller_phone = value
                            log.info(f"📞 Extracted phone from session attribute {key}: {value}")
                            return
            
            # Try to get phone from session metadata
            if hasattr(session, 'metadata') and session.metadata:
                log.info(f"🔄 Session metadata: {session.metadata}")
                for key, value in session.metadata.items():
                    log.info(f"🔄 Session metadata {key}: {value}")
                    if 'phone' in key.lower() or 'sip' in key.lower():
                        if isinstance(value, str) and '+' in value:
                            self.caller_phone = value
                            log.info(f"📞 Extracted phone from session metadata {key}: {value}")
                            return
            
            # Try to get phone from session context
            if hasattr(session, 'context') and session.context:
                log.info(f"🔄 Session context: {session.context}")
                if hasattr(session.context, 'phone') and session.context.phone:
                    self.caller_phone = session.context.phone
                    log.info(f"📞 Extracted phone from session context: {session.context.phone}")
                    return
            
            # Try to get phone from session room if available
            if hasattr(session, 'room') and session.room:
                log.info("🔄 Trying to extract from session room...")
                phone = await self._extract_phone_from_room(session.room)
                if phone:
                    self.caller_phone = phone
                    log.info(f"📞 Extracted phone from session room: {phone}")
                    return
            
            log.info("🔄 No phone number found in session context")
            
        except Exception as e:
            log.error(f"⚠️ Session context phone extraction failed: {e}")
            import traceback
            log.error(f"⚠️ Traceback: {traceback.format_exc()}")

    async def _terminate_call_after_delay(self):
        """Terminate the call after a delay to allow the user to hear the confirmation"""
        # Use the agent's own job context instead of global
        job_context = self.job_context
        
        try:
            log.info("🔧 Starting automatic call termination sequence...")
            log.info(f"🔧 Current session: {self.current_session}")
            log.info(f"🔧 Session type: {type(self.current_session)}")
            log.info(f"🔧 Using agent's own job context: {job_context}")
            
            # Wait for 2 seconds to allow the user to hear the complete confirmation message
            await asyncio.sleep(2.0)
            
            # Set termination flag AFTER waiting for confirmation message
            self.termination_started = True
            
            if self.current_session:
                # Check if session is still active
                log.info("🔧 Checking session status...")
                if hasattr(self.current_session, 'is_closed'):
                    log.info(f"🔧 Session is_closed: {self.current_session.is_closed}")
                    if self.current_session.is_closed:
                        log.info("🔧 Session already closed, skipping termination")
                        return
                
                # Send a final goodbye message before terminating
                try:
                    log.info("🔧 Sending final goodbye message...")
                    await asyncio.wait_for(
                        self.current_session.generate_reply(
                            instructions="Say: Thank you for choosing Up Closets of NOVA! We look forward to helping you design your dream closet. Goodbye!"
                        ),
                        timeout=2.0
                    )
                    log.info("🔧 Final message sent successfully")
                    # Wait for the message to be fully spoken
                    await asyncio.sleep(1.5)
                except asyncio.TimeoutError:
                    log.warning("⚠️ Final message generation timed out, proceeding with termination")
                except Exception as e:
                    log.error(f"⚠️ Error sending final message: {e}")
                
                # Simplified termination approach - focus on what actually works
                try:
                    log.info("🔧 Starting simplified termination sequence...")
                    
                    # Add timeout to prevent hanging
                    termination_timeout = 10.0  # 10 seconds max for termination
                    
                    async def terminate_with_timeout():
                        # Method 1: Try to terminate via job context room (most reliable)
                        if job_context and hasattr(job_context, 'room') and job_context.room:
                            room = job_context.room
                            log.info(f"🔧 Terminating via job context room: {room}")
                            
                            # Get all participants and disconnect them
                            participants = room.remote_participants
                            log.info(f"🔧 Found {len(participants)} participants to disconnect")
                            
                            for participant_id, participant in participants.items():
                                try:
                                    log.info(f"🔧 Disconnecting participant: {participant_id}")
                                    await participant.disconnect()
                                    log.info(f"🔧 Successfully disconnected participant: {participant_id}")
                                except Exception as e:
                                    log.error(f"⚠️ Error disconnecting participant {participant_id}: {e}")
                            
                            # Try to close the room
                            try:
                                log.info("🔧 Closing room...")
                                await room.close()
                                log.info("🔧 Room closed successfully")
                            except Exception as e:
                                log.error(f"⚠️ Error closing room: {e}")
                        
                        # Method 2: Try to terminate via session room
                        if hasattr(self.current_session, 'room') and self.current_session.room:
                            room = self.current_session.room
                            log.info(f"🔧 Terminating via session room: {room}")
                            
                            # Get all participants and disconnect them
                            participants = room.remote_participants
                            log.info(f"🔧 Found {len(participants)} participants to disconnect")
                            
                            for participant_id, participant in participants.items():
                                try:
                                    log.info(f"🔧 Disconnecting participant: {participant_id}")
                                    await participant.disconnect()
                                    log.info(f"🔧 Successfully disconnected participant: {participant_id}")
                                except Exception as e:
                                    log.error(f"⚠️ Error disconnecting participant {participant_id}: {e}")
                            
                            # Try to close the room
                            try:
                                log.info("🔧 Closing session room...")
                                await room.close()
                                log.info("🔧 Session room closed successfully")
                            except Exception as e:
                                log.error(f"⚠️ Error closing session room: {e}")
                        
                        # Method 3: Try LiveKit agent termination methods
                        try:
                            log.info("🔧 Attempting LiveKit agent termination methods...")
                            
                            # Try to stop the agent session
                            if hasattr(self.current_session, 'stop'):
                                try:
                                    log.info("🔧 Attempting to stop session...")
                                    await self.current_session.stop()
                                    log.info("🔧 Session stopped successfully")
                                except Exception as e:
                                    log.warning(f"⚠️ Session stop failed: {e}")
                            
                            # Try to disconnect the session
                            if hasattr(self.current_session, 'disconnect'):
                                try:
                                    log.info("🔧 Attempting to disconnect session...")
                                    await self.current_session.disconnect()
                                    log.info("🔧 Session disconnected successfully")
                                except Exception as e:
                                    log.warning(f"⚠️ Session disconnect failed: {e}")
                            
                            # Try to close the session
                            if hasattr(self.current_session, 'close'):
                                try:
                                    log.info("🔧 Attempting to close session...")
                                    await self.current_session.close()
                                    log.info("🔧 Session closed successfully")
                                except Exception as e:
                                    log.warning(f"⚠️ Session close failed: {e}")
                            
                            # Try to end the session
                            if hasattr(self.current_session, 'end'):
                                try:
                                    log.info("🔧 Attempting to end session...")
                                    await self.current_session.end()
                                    log.info("🔧 Session ended successfully")
                                except Exception as e:
                                    log.warning(f"⚠️ Session end failed: {e}")
                        except Exception as e:
                            log.warning(f"⚠️ Error in LiveKit agent termination: {e}")
                        
                        # Method 4: Try direct LiveKit room disconnect
                        try:
                            if job_context and hasattr(job_context, 'room') and job_context.room:
                                room = job_context.room
                                log.info("🔧 Attempting direct LiveKit room disconnect...")
                                
                                # Try to disconnect all participants directly
                                participants = room.remote_participants
                                for participant_id, participant in participants.items():
                                    try:
                                        log.info(f"🔧 Direct disconnecting participant: {participant_id}")
                                        # Try different disconnect methods
                                        if hasattr(participant, 'disconnect'):
                                            await participant.disconnect()
                                        elif hasattr(participant, 'remove'):
                                            await participant.remove()
                                        elif hasattr(participant, 'kick'):
                                            await participant.kick()
                                        log.info(f"🔧 Successfully disconnected participant: {participant_id}")
                                    except Exception as e:
                                        log.error(f"⚠️ Error disconnecting participant {participant_id}: {e}")
                                
                                # Try to disconnect the room itself
                                if hasattr(room, 'disconnect'):
                                    try:
                                        log.info("🔧 Disconnecting room...")
                                        await room.disconnect()
                                        log.info("🔧 Room disconnected successfully")
                                    except Exception as e:
                                        log.error(f"⚠️ Error disconnecting room: {e}")
                        except Exception as e:
                            log.warning(f"⚠️ Error in direct LiveKit room disconnect: {e}")
                        
                        # Method 5: Try Twilio call termination as last resort
                        try:
                            if job_context and hasattr(job_context, 'room') and job_context.room:
                                room = job_context.room
                                participants = room.remote_participants
                                for participant_id, participant in participants.items():
                                    if participant_id.startswith('sip_'):
                                        try:
                                            log.info(f"🔧 Attempting Twilio call termination for: {participant_id}")
                                            
                                            # Get Twilio call SID from participant attributes
                                            if hasattr(participant, 'attributes') and participant.attributes:
                                                call_sid = participant.attributes.get('sip.twilio.callSid')
                                                if call_sid:
                                                    log.info(f"🔧 Found Twilio call SID: {call_sid}")
                                                    await self._terminate_twilio_call(call_sid)
                                                else:
                                                    log.warning("🔧 No Twilio call SID found in participant attributes")
                                        except Exception as e:
                                            log.error(f"⚠️ Error terminating Twilio call: {e}")
                        except Exception as e:
                            log.warning(f"⚠️ Error in Twilio call termination: {e}")
                        
                        # Method 6: Force terminate by raising an exception to break the session
                        try:
                            log.info("🔧 Attempting force termination by breaking session...")
                            # Try to access the underlying session and force close it
                            if hasattr(self.current_session, '_room') and self.current_session._room:
                                log.info("🔧 Force closing _room...")
                                await self.current_session._room.close()
                                log.info("🔧 _room force closed")
                            
                            # Try to access the session's internal connection
                            if hasattr(self.current_session, '_connection') and self.current_session._connection:
                                log.info("🔧 Force closing session connection...")
                                await self.current_session._connection.close()
                                log.info("🔧 Session connection force closed")
                            
                            # Try to access the session's internal agent
                            if hasattr(self.current_session, '_agent') and self.current_session._agent:
                                log.info("🔧 Force stopping session agent...")
                                if hasattr(self.current_session._agent, 'stop'):
                                    await self.current_session._agent.stop()
                                    log.info("🔧 Session agent force stopped")
                        except Exception as e:
                            log.warning(f"⚠️ Error in force termination: {e}")
                        
                        # Method 7: Try to terminate the job context directly
                        try:
                            if job_context:
                                log.info("🔧 Attempting to terminate job context directly...")
                                if hasattr(job_context, 'disconnect'):
                                    await job_context.disconnect()
                                    log.info("🔧 Job context disconnected")
                                if hasattr(job_context, 'close'):
                                    await job_context.close()
                                    log.info("🔧 Job context closed")
                                if hasattr(job_context, 'stop'):
                                    await job_context.stop()
                                    log.info("🔧 Job context stopped")
                        except Exception as e:
                            log.warning(f"⚠️ Error terminating job context: {e}")
                        
                        # Clear session reference
                        log.info("🔧 Clearing session reference...")
                        self.current_session = None
                        log.info("🔧 Session reference cleared")
                        
                        # Method 8: Try to use LiveKit's built-in session termination
                        try:
                            log.info("🔧 Attempting LiveKit built-in session termination...")
                            # Try to access the session's internal methods
                            if hasattr(self.current_session, '_session') and self.current_session._session:
                                session = self.current_session._session
                                if hasattr(session, 'close'):
                                    await session.close()
                                    log.info("🔧 Internal session closed")
                                if hasattr(session, 'disconnect'):
                                    await session.disconnect()
                                    log.info("🔧 Internal session disconnected")
                            
                            # Try to access the session's room directly
                            if hasattr(self.current_session, 'room') and self.current_session.room:
                                room = self.current_session.room
                                # Try to remove all participants
                                participants = room.remote_participants
                                for participant_id in list(participants.keys()):
                                    try:
                                        log.info(f"🔧 Removing participant: {participant_id}")
                                        if hasattr(room, 'remove_participant'):
                                            await room.remove_participant(participant_id)
                                            log.info(f"🔧 Participant {participant_id} removed")
                                    except Exception as e:
                                        log.error(f"⚠️ Error removing participant {participant_id}: {e}")
                        except Exception as e:
                            log.warning(f"⚠️ Error in LiveKit built-in termination: {e}")
                    
                    # Execute termination with timeout
                    try:
                        await asyncio.wait_for(terminate_with_timeout(), timeout=termination_timeout)
                        log.info("🔧 Call termination sequence completed successfully")
                    except asyncio.TimeoutError:
                        log.error(f"⚠️ Termination timed out after {termination_timeout} seconds")
                        # Force clear session reference even on timeout
                        self.current_session = None
                        log.info("🔧 Session reference cleared due to timeout")
                except Exception as e:
                    log.error(f"⚠️ Error in termination sequence: {e}")
                    import traceback
                    log.error(f"⚠️ Termination traceback: {traceback.format_exc()}")
            else:
                log.warning("🔧 No current session available for termination")
                
        except Exception as e:
            log.error(f"⚠️ Error in automatic call termination: {e}")
            import traceback
            log.error(f"⚠️ Main termination traceback: {traceback.format_exc()}")

    async def _terminate_twilio_call(self, call_sid: str):
        """Terminate Twilio call using Twilio API"""
        try:
            import os
            import aiohttp
            
            # Get Twilio credentials from environment
            account_sid = os.getenv('TWILIO_ACCOUNT_SID')
            auth_token = os.getenv('TWILIO_AUTH_TOKEN')
            
            if not account_sid or not auth_token:
                log.warning("🔧 Twilio credentials not found in environment variables")
                return
            
            log.info(f"🔧 Terminating Twilio call: {call_sid}")
            
            # Make API call to terminate the call
            url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls/{call_sid}.json"
            
            # Try multiple termination methods
            termination_statuses = ['completed', 'canceled']
            
            for status in termination_statuses:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.post(
                            url,
                            auth=aiohttp.BasicAuth(account_sid, auth_token),
                            data={'Status': status}
                        ) as response:
                            if response.status == 200:
                                log.info(f"🔧 Successfully terminated Twilio call with status '{status}': {call_sid}")
                                return
                            else:
                                log.warning(f"⚠️ Failed to terminate Twilio call with status '{status}': {response.status} - {await response.text()}")
                except Exception as e:
                    log.warning(f"⚠️ Error terminating Twilio call with status '{status}': {e}")
                    continue
            
            log.error(f"⚠️ All Twilio termination attempts failed for call: {call_sid}")
                        
        except Exception as e:
            log.error(f"⚠️ Error terminating Twilio call: {e}")
            import traceback
            log.error(f"⚠️ Twilio termination traceback: {traceback.format_exc()}")

    async def _immediate_termination_backup(self):
        """Immediate termination backup that runs in parallel with the main termination"""
        try:
            log.info("🔧 Starting immediate termination backup...")
            
            # Wait a bit longer than the main termination
            await asyncio.sleep(8.0)  # Wait 8 seconds
            
            # Check if termination already succeeded
            if self.termination_started and not self.current_session:
                log.info("🔧 Termination already succeeded, backup not needed")
                return
            
            log.info("🔧 Main termination may have failed, trying backup methods...")
            
            # Try to access the job context directly
            if self.job_context and hasattr(self.job_context, 'room') and self.job_context.room:
                room = self.job_context.room
                log.info("🔧 Backup: Attempting direct room termination...")
                
                # Try to disconnect all participants
                participants = room.remote_participants
                for participant_id, participant in participants.items():
                    try:
                        log.info(f"🔧 Backup: Force disconnecting {participant_id}")
                        # Try multiple disconnect methods
                        if hasattr(participant, 'disconnect'):
                            await participant.disconnect()
                        if hasattr(participant, 'remove'):
                            await participant.remove()
                        if hasattr(participant, 'kick'):
                            await participant.kick()
                        log.info(f"🔧 Backup: Successfully disconnected {participant_id}")
                    except Exception as e:
                        log.error(f"⚠️ Backup: Error disconnecting {participant_id}: {e}")
                
                # Try to close the room
                try:
                    if hasattr(room, 'close'):
                        await room.close()
                        log.info("🔧 Backup: Room closed")
                    if hasattr(room, 'disconnect'):
                        await room.disconnect()
                        log.info("🔧 Backup: Room disconnected")
                except Exception as e:
                    log.error(f"⚠️ Backup: Error closing room: {e}")
            
            # Force clear session
            self.current_session = None
            self.termination_started = True
            log.info("🔧 Backup: Session cleared and termination marked as started")
            
        except Exception as e:
            log.error(f"⚠️ Error in immediate termination backup: {e}")
            import traceback
            log.error(f"⚠️ Backup traceback: {traceback.format_exc()}")


# ------------------------------------------------------------
# 🚀 ENTRYPOINT
# ------------------------------------------------------------
async def entrypoint(ctx: JobContext):
    global current_job_context
    
    log.info("🚀 Starting Up Closets consultation agent (realtime mode)")
    
    # Store job context globally for termination
    current_job_context = ctx
    log.info("🔧 Job context stored globally")

    google_api_key = os.getenv("GOOGLE_API_KEY")
    if not google_api_key:
        raise RuntimeError("Missing GOOGLE_API_KEY in environment variables!")

    session = AgentSession(
        llm=google.beta.realtime.RealtimeModel(
            voice="Aoede",
            api_key=google_api_key,
            temperature=0.2,  # Lower = more consistent tone
        ),
    )

    agent = UpClosetsAgent(job_context=ctx)
    await ctx.connect()

    # --- Extract caller phone number from room participants ---
    caller_phone = None
    try:
        # Wait for participants to join
        await asyncio.sleep(2.0)  # Give time for SIP participant to join
        
        room = ctx.room
        if room:
            log.info(f"Room participants: {list(room.remote_participants.keys())}")
            
            # Get all participants in the room
            participants = room.remote_participants
            for participant_id, participant in participants.items():
                log.info(f"Processing participant: {participant_id}")
                log.info(f"Participant kind: {getattr(participant, 'kind', 'unknown')}")
                log.info(f"Participant attributes: {getattr(participant, 'attributes', {})}")
                
                # Extract phone number from participant ID (format: sip_+919182367798)
                if participant_id.startswith('sip_'):
                    phone_from_id = participant_id.replace('sip_', '')
                    if phone_from_id.startswith('+'):
                        caller_phone = phone_from_id
                        log.info(f"📞 Extracted phone number from participant ID: {caller_phone}")
                        break
                
                # Check if participant has SIP attributes
                if hasattr(participant, 'attributes') and participant.attributes:
                    # Look for SIP phone number in attributes
                    sip_phone = participant.attributes.get('sip.phoneNumber')
                    if sip_phone:
                        caller_phone = sip_phone
                        log.info(f"📞 Extracted caller phone number from SIP attributes: {caller_phone}")
                        break
                
                # Alternative: check participant metadata
                if hasattr(participant, 'metadata') and participant.metadata:
                    # Look for phone number in metadata
                    phone_metadata = participant.metadata.get('phoneNumber') or participant.metadata.get('from')
                    if phone_metadata:
                        caller_phone = phone_metadata
                        log.info(f"📞 Extracted caller phone number from metadata: {caller_phone}")
                        break
    except Exception as e:
        log.error(f"⚠️ Failed to extract caller phone number: {e}")

    # Store caller phone in agent for later use
    if caller_phone:
        agent.caller_phone = caller_phone
        log.info(f"✅ Caller phone number stored in agent: {caller_phone}")
        # Update global agent reference
        global current_agent
        current_agent = agent
        log.info("🔧 Updated global current_agent with phone number")
    else:
        log.warning("⚠️ No caller phone number could be extracted")
        # Set a fallback phone number to avoid "unknown" in database
        agent.caller_phone = "extracted_failed"
        log.info("🔄 Set fallback phone number: extracted_failed")

    # --- Start the agent session ---
    await session.start(
        room=ctx.room,
        agent=agent,
        room_input_options=RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC(),
        ),
    )

    # --- Trigger greeting automatically right after startup ---
    asyncio.create_task(agent.on_start(session))


# ------------------------------------------------------------
# 🏁 MAIN RUNNER
# ------------------------------------------------------------
if __name__ == "__main__":
    agents.cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="upclosets_consultation_agent",
        )
    )
