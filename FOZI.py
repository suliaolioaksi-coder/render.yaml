#!/usr/bin/env python3
"""
Telegram OTP Bot - Complete Implementation
Monitors IVASMS.com for new OTPs and sends them to Telegram groups
Includes Flask web dashboard for monitoring and control
"""

import os
import json
import asyncio
import logging
import re
import requests
import threading
import time
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request, render_template
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import func
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
from telegram import Bot

# Load environment variables
load_dotenv()

# Configure logging with debug support
log_level = logging.DEBUG if os.environ.get('DEBUG') == '1' else logging.INFO
logging.basicConfig(
    level=log_level,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('otp_bot.log', mode='a') if os.path.exists('.') else logging.NullHandler()
    ]
)
logger = logging.getLogger(__name__)

# ================================
# FLASK APP SETUP
# ================================

class Base(DeclarativeBase):
    pass

db = SQLAlchemy(model_class=Base)

# Create Flask app
app = Flask(__name__)
app.secret_key = os.environ.get("SESSION_SECRET", "telegram-otp-bot-secret-key")
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Database configuration
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///bot.db")
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_recycle": 300,
    "pool_pre_ping": True,
}
db.init_app(app)

# ================================
# DATABASE MODELS
# ================================

class OTPLog(db.Model):
    """Model to store OTP processing logs for statistics and tracking"""
    id = db.Column(db.Integer, primary_key=True)
    otp_code = db.Column(db.String(20), nullable=False)
    phone_number = db.Column(db.String(20), nullable=True)
    service_name = db.Column(db.String(100), nullable=True)
    raw_message = db.Column(db.Text, nullable=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sent_to_telegram = db.Column(db.Boolean, default=False, nullable=False)
    
    def __repr__(self):
        return f'<OTPLog {self.id}: {self.otp_code} - {self.service_name}>'

class BotStats(db.Model):
    """Model to store bot statistics and status"""
    id = db.Column(db.Integer, primary_key=True)
    stat_name = db.Column(db.String(50), unique=True, nullable=False)
    stat_value = db.Column(db.String(255), nullable=True)
    last_updated = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    
    def __repr__(self):
        return f'<BotStats {self.stat_name}: {self.stat_value}>'

# ================================
# UTILITY FUNCTIONS
# ================================

def format_otp_message(otp_data):
    """Format OTP data for Telegram with touch-to-copy functionality"""
    otp = otp_data.get('otp', 'N/A')
    phone = otp_data.get('phone', 'N/A')
    service = otp_data.get('service', 'Unknown')
    timestamp = otp_data.get('timestamp', datetime.now().strftime('%H:%M:%S'))
    
    message = f"""🔐 <b>New OTP Received</b>

🔢 OTP: <code>{otp}</code>
📱 Number: <code>{phone}</code>
🌐 Service: <b>{service}</b>
⏰ Time: {timestamp}

<i>Tap the OTP to copy it!</i>"""
    
    return message

def format_multiple_otps(otp_list):
    """Format multiple OTPs into a single message"""
    if not otp_list:
        return "No new OTPs found."
    
    if len(otp_list) == 1:
        return format_otp_message(otp_list[0])
    
    header = f"🔐 <b>{len(otp_list)} New OTPs Received</b>\n\n"
    
    messages = []
    for i, otp_data in enumerate(otp_list, 1):
        otp = otp_data.get('otp', 'N/A')
        phone = otp_data.get('phone', 'N/A')
        service = otp_data.get('service', 'Unknown')
        
        msg = f"<b>{i}.</b> <code>{otp}</code> | {service} | <code>{phone}</code>"
        messages.append(msg)
    
    footer = "\n\n<i>Tap any OTP to copy it!</i>"
    
    return header + "\n".join(messages) + footer

def extract_otp_from_text(text):
    """Extract OTP code from SMS text using various patterns"""
    if not text:
        return None
    
    patterns = [
        r'\b(\d{6})\b',  # 6-digit codes
        r'\b(\d{5})\b',  # 5-digit codes
        r'\b(\d{4})\b',  # 4-digit codes
        r'code[:\s]*(\d+)',  # "code: 123456"
        r'verification[:\s]*(\d+)',  # "verification: 123456"
        r'otp[:\s]*(\d+)',  # "otp: 123456"
        r'pin[:\s]*(\d+)',  # "pin: 123456"
    ]
    
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    
    return None

def clean_phone_number(phone):
    """Clean and format phone number"""
    if not phone:
        return "N/A"
    
    cleaned = re.sub(r'[^\d+]', '', phone)
    
    if cleaned and not cleaned.startswith('+'):
        if cleaned.startswith('88'):  # Bangladesh numbers
            cleaned = '+' + cleaned
        elif len(cleaned) >= 10:
            cleaned = '+' + cleaned
    
    return cleaned or phone

def clean_service_name(service):
    """Clean and format service name"""
    if not service:
        return "Unknown"
    
    cleaned = service.strip().title()
    
    service_mappings = {
        'fb': 'Facebook',
        'google': 'Google',
        'whatsapp': 'WhatsApp',
        'telegram': 'Telegram',
        'instagram': 'Instagram',
        'twitter': 'Twitter',
        'linkedin': 'LinkedIn',
        'tiktok': 'TikTok',
        'snapchat': 'Snapchat',
        'discord': 'Discord'
    }
    
    service_lower = cleaned.lower()
    for key, value in service_mappings.items():
        if key in service_lower:
            return value
    
    return cleaned

def get_status_message(stats):
    """Generate status message for bot health check"""
    uptime = stats.get('uptime', 'Unknown')
    total_otps = stats.get('total_otps_sent', 0)
    last_check = stats.get('last_check', 'Never')
    cache_size = stats.get('cache_size', 0)
    
    return f"""🤖 <b>Bot Status</b>

⚡ Status: <b>Online</b>
⏱️ Uptime: {uptime}
📨 Total OTPs Sent: <b>{total_otps}</b>
🔍 Last Check: {last_check}
💾 Cache Size: {cache_size} items

<i>Bot is running and monitoring for new OTPs</i>"""

# ================================
# OTP FILTER CLASS
# ================================

class OTPFilter:
    """Manages OTP filtering to prevent duplicates"""
    
    def __init__(self, cache_file='otp_cache.json', expire_minutes=30):
        self.cache_file = cache_file
        self.expire_minutes = expire_minutes
        self.cache = self._load_cache()
    
    def _load_cache(self):
        """Load existing cache from file"""
        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, 'r') as f:
                    return json.load(f)
            except (json.JSONDecodeError, FileNotFoundError):
                pass
        return {}
    
    def _save_cache(self):
        """Save cache to file"""
        try:
            with open(self.cache_file, 'w') as f:
                json.dump(self.cache, f, indent=2)
        except Exception as e:
            logger.error(f"Error saving cache: {e}")
    
    def _cleanup_expired(self):
        """Remove expired entries from cache"""
        current_time = datetime.now()
        expired_keys = []
        
        for key, entry in self.cache.items():
            try:
                entry_time = datetime.fromisoformat(entry['timestamp'])
                if current_time - entry_time > timedelta(minutes=self.expire_minutes):
                    expired_keys.append(key)
            except (KeyError, ValueError):
                expired_keys.append(key)
        
        for key in expired_keys:
            del self.cache[key]
    
    def _generate_key(self, otp_data):
        """Generate unique key for OTP entry"""
        otp = otp_data.get('otp', '')
        phone = otp_data.get('phone', '')
        service = otp_data.get('service', '')
        return f"{otp}_{phone}_{service}"
    
    def is_duplicate(self, otp_data):
        """Check if OTP has been processed recently"""
        self._cleanup_expired()
        key = self._generate_key(otp_data)
        return key in self.cache
    
    def add_otp(self, otp_data):
        """Add OTP to cache to mark as processed"""
        key = self._generate_key(otp_data)
        self.cache[key] = {
            'timestamp': datetime.now().isoformat(),
            'otp': otp_data.get('otp', ''),
            'phone': otp_data.get('phone', ''),
            'service': otp_data.get('service', '')
        }
        self._save_cache()
    
    def filter_new_otps(self, otp_list):
        """Filter out duplicate OTPs from a list"""
        new_otps = []
        
        for otp_data in otp_list:
            if not self.is_duplicate(otp_data):
                new_otps.append(otp_data)
                self.add_otp(otp_data)
        
        return new_otps
    
    def get_cache_stats(self):
        """Get statistics about cached OTPs"""
        self._cleanup_expired()
        return {
            'total_cached': len(self.cache),
            'cache_file': self.cache_file,
            'expire_minutes': self.expire_minutes
        }
    
    def clear_cache(self):
        """Clear all cached OTPs"""
        self.cache = {}
        self._save_cache()
        return "Cache cleared successfully"

# ================================
# IVASMS SCRAPER CLASS
# ================================

class IVASMSScraper:
    def __init__(self, email, password):
        self.email = email
        self.password = password
        self.session = requests.Session()
        self.base_url = "https://www.ivasms.com"
        self.is_logged_in = False

        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        })

    def login(self):
        try:
            login_url = f"{self.base_url}/login"
            response = self.session.get(login_url)
            if response.status_code != 200:
                logger.error("Login page unreachable.")
                return False

            soup = BeautifulSoup(response.content, 'html.parser')
            csrf_input = soup.find('input', {'name': '_token'})
            csrf_token = csrf_input.get('value', '') if csrf_input else ''

            login_data = {
                'email': self.email,
                'password': self.password,
                '_token': csrf_token
            }

            login_response = self.session.post(login_url, data=login_data)
            if login_response.status_code == 200 and "logout" in login_response.text.lower():
                self.is_logged_in = True
                logger.info("✅ Login successful")
                return True

            logger.error("❌ Login failed")
            return False
        except Exception as e:
            logger.error(f"Login error: {e}")
            return False

    def fetch_messages(self):
        if not self.is_logged_in:
            if not self.login():
                return []

        try:
            url = f"{self.base_url}/portal/live/my_sms"
            response = self.session.get(url)
            if response.status_code != 200:
                logger.error("Failed to load SMS page.")
                return []

            soup = BeautifulSoup(response.content, 'html.parser')
            return self._extract_messages(soup)
        except Exception as e:
            logger.error(f"Error fetching messages: {e}")
            return []

    def _extract_messages(self, soup):
        messages = []

        rows = soup.find_all('tr')
        for row in rows[1:]:
            cells = row.find_all('td')
            if len(cells) < 3:
                continue

            phone = clean_phone_number(cells[0].text)
            service = clean_service_name(cells[1].text)
            raw_text = cells[2].text.strip()
            otp = extract_otp_from_text(raw_text)

            if otp:
                messages.append({
                    'otp': otp,
                    'phone': phone or "N/A",
                    'service': service or "Unknown",
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'raw_message': raw_text
                })

        return messages

# ================================
# TELEGRAM BOT CLASS
# ================================

class TelegramOTPBot:
    def __init__(self, token, group_id):
        self.token = token
        self.group_id = group_id
        self.bot = Bot(token=token)
        self.start_time = datetime.now()


    async def send_otp_message(self, otp_data):
        """Send OTP message to Telegram group"""
        try:
            message = format_otp_message(otp_data)
            await self.bot.send_message(
                chat_id=self.group_id,
                text=message,
                parse_mode='HTML'
            )
            return True
        except Exception as e:
            logger.error(f"Error sending OTP message: {e}")
            return False

    async def send_multiple_otps(self, otp_list):
        """Send multiple OTPs in a single message"""
        try:
            message = format_multiple_otps(otp_list)
            await self.bot.send_message(
                chat_id=self.group_id,
                text=message,
                parse_mode='HTML'
            )
            return True
        except Exception as e:
            logger.error(f"Error sending multiple OTPs: {e}")
            return False

    async def send_test_message(self):
        """Send a test message to verify bot functionality"""
        try:
            test_message = """🧪 <b>Test Message</b>

This is a test message to verify that the Telegram OTP Bot is working correctly.

✅ Bot is online and functional
✅ Message formatting is working
✅ Connection to Telegram is established

<i>Test completed successfully!</i>"""
            
            await self.bot.send_message(
                chat_id=self.group_id,
                text=test_message,
                parse_mode='HTML'
            )
            return True
        except Exception as e:
            logger.error(f"Error sending test message: {e}")
            return False

# ================================
# MAIN BOT CONTROLLER
# ================================

class OTPBotController:
    def __init__(self):
        self.scraper = None
        self.telegram_bot = None
        self.otp_filter = OTPFilter()
        self.is_running = False
        self.monitor_thread = None
        self.start_time = datetime.now()
        
        # Initialize components
        self._init_scraper()
        self._init_telegram_bot()

    def _init_scraper(self):
        """Initialize IVASMS scraper with error handling"""
        try:
            email = os.environ.get("IVASMS_EMAIL")
            password = os.environ.get("IVASMS_PASSWORD")
            
            if not email or not password:
                logger.warning("IVASMS credentials not found in environment variables. Scraper will not be initialized.")
                logger.debug(f"Email: {'Found' if email else 'Missing'}, Password: {'Found' if password else 'Missing'}")
                return False
            
            self.scraper = IVASMSScraper(email, password)
            logger.info("IVASMS scraper initialized successfully")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize IVASMS scraper: {e}")
            return False

    def _init_telegram_bot(self):
        """Initialize Telegram bot with hardcoded token and group/chat IDs"""
        try:
            # Your credentials
            token = "8432141146:AAEG_MbHeKpCyXnTM5lEiQUwyoOf5m7ROkE"
            group_id = "-1003862948715"  # Telegram group UID

            self.telegram_bot = TelegramOTPBot(token, group_id)
            logger.info("Telegram bot initialized successfully with new token and group ID")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize Telegram bot: {e}")
            return False

    def start_monitoring(self):
        """Start OTP monitoring in background thread with proper validation"""
        if self.is_running:
            return "Monitoring is already running"
        
        if not self.scraper:
            logger.error("IVASMS scraper not initialized. Please check your credentials.")
            return "Error: IVASMS scraper not initialized. Please check your IVASMS_EMAIL and IVASMS_PASSWORD environment variables."
        
        if not self.telegram_bot:
            logger.error("Telegram bot not initialized. Please check your credentials.")
            return "Error: Telegram bot not initialized. Please check your TELEGRAM_BOT_TOKEN and TELEGRAM_GROUP_ID environment variables."
        
        try:
            self.is_running = True
            self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self.monitor_thread.start()
            
            logger.info("OTP monitoring started successfully")
            return "OTP monitoring started successfully"
        except Exception as e:
            logger.error(f"Failed to start monitoring: {e}")
            self.is_running = False
            return f"Error starting monitoring: {str(e)}"

    def stop_monitoring(self):
        """Stop OTP monitoring"""
        self.is_running = False
        logger.info("OTP monitoring stopped")
        return "OTP monitoring stopped"
