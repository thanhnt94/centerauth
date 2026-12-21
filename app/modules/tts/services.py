import os
import re
import hashlib
import asyncio
import edge_tts
from gtts import gTTS
import logging
import json
import base64
import httpx
import sqlite3
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

class AudioGenerator:
    PROMPT_REGEX = re.compile(r'^\s*([a-zA-Z0-9_-]+):\s*(.+)$', re.MULTILINE)
    
    # Premium Microsoft Edge TTS Voices mapping
    EDGE_VOICES = {
        'ja': 'ja-JP-NanamiNeural',
        'vi': 'vi-VN-HoaiMyNeural',
        'en': 'en-US-AriaNeural',
        'zh': 'zh-CN-XiaoxiaoNeural',
        'ko': 'ko-KR-SunHiNeural',
        'fr': 'fr-FR-DeniseNeural',
        'de': 'de-DE-KillianNeural',
        'es': 'es-ES-ElviraNeural',
        'ru': 'ru-RU-SvetlanaNeural',
        'it': 'it-IT-ElsaNeural'
    }


    @classmethod
    def _get_socks5_proxy(cls):
        """Proxy for outbound TTS: env SOCKS5_PROXY, else CentralAuth system_settings.socks5_proxy (WARP)."""
        proxy = (os.getenv("SOCKS5_PROXY") or "").strip()
        if proxy:
            return proxy
        try:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            db_path = os.path.abspath(os.path.join(base_dir, "..", "..", "Storage", "database", "CentralAuth.db"))
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                row = con.execute("select value from system_settings where key='socks5_proxy'").fetchone()
            finally:
                con.close()
            if row and row[0] and str(row[0]).strip():
                return str(row[0]).strip()
        except Exception as e:
            logger.warning(f"[TTS PROXY] Could not read socks5_proxy setting: {e}")
        return None

    @staticmethod
    def parse_segments(text: str, default_lang: str = "vi"):
        if not text:
            return []
            
        segments = []
        
        # Check if text is in bracket format, e.g., [ja:人生][vi:cuộc đời]
        bracket_matches = re.findall(r'\[([a-zA-Z0-9_-]+):\s*([^\]]+)\]', text)
        if bracket_matches:
            for lang, content in bracket_matches:
                segments.append({
                    'text': content.strip(),
                    'lang': lang.strip().lower()
                })
            return segments
            
        # Fallback to line-by-line format: e.g. ja: 人生 \n vi: cuộc đời
        lines = text.split('\n')
        current_lang = default_lang if default_lang not in ("multi", "auto") else "vi"
        
        for line in lines:
            line_str = line.strip()
            if not line_str:
                continue 
                
            match = AudioGenerator.PROMPT_REGEX.match(line)
            if match:
                lang = match.group(1).strip().lower()
                content = match.group(2).strip()
                current_lang = lang
                segments.append({
                    'text': content,
                    'lang': lang
                })
            else:
                segments.append({
                    'text': line_str,
                    'lang': current_lang
                })
                
        return segments

    @classmethod
    async def generate_google_cloud_tts(cls, text: str, lang: str, api_key: str, output_path: str, voice_name: str = None) -> bool:
        try:
            if not voice_name:
                # Map standard languages to Google Cloud TTS voices (Neural2 is premium and very high quality)
                voice_map = {
                    "vi": "vi-VN-Neural2-A",
                    "en": "en-US-Neural2-H",
                    "ja": "ja-JP-Neural2-C",
                    "zh": "zh-CN-Neural2-C",
                    "ko": "ko-KR-Neural2-A",
                    "fr": "fr-FR-Neural2-B",
                    "de": "de-DE-Neural2-F",
                    "es": "es-ES-Neural2-F",
                    "ru": "ru-RU-Wavenet-A",
                    "it": "it-IT-Neural2-C"
                }
                base_lang = lang.split('-')[0].lower()
                voice_name = voice_map.get(base_lang, "en-US-Neural2-H")

            lang_code = lang
            if voice_name and len(voice_name.split("-")) >= 2:
                lang_code = "-".join(voice_name.split("-")[:2])

            url = f"https://texttospeech.googleapis.com/v1/text:synthesize?key={api_key}"
            payload = {
                "input": {"text": text},
                "voice": {
                    "languageCode": lang_code,
                    "name": voice_name
                },
                "audioConfig": {
                    "audioEncoding": "MP3"
                }
            }
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json=payload, timeout=20.0)
                if response.status_code == 200:
                    data = response.json()
                    audio_content = data.get("audioContent")
                    if audio_content:
                        with open(output_path, "wb") as f:
                            f.write(base64.b64decode(audio_content))
                        logger.info(f"[TTS GOOGLE CLOUD SUCCESS] Synthesized lang '{lang}' using voice '{voice_name}'")
                        return True
                logger.error(f"[TTS GOOGLE CLOUD ERROR] API responded {response.status_code}: {response.text}")
        except Exception as e:
            logger.error(f"[TTS GOOGLE CLOUD EXCEPTION] {e}")
        return False

    @classmethod
    async def generate_tts(cls, text: str, output_path: str, default_lang: str = "auto", bypass_parsing: bool = False, custom_voices: dict = None) -> bool:
        """
        Generates premium TTS audio file using Google Cloud TTS (if configured),
        Microsoft Edge TTS as primary fallback, and Google TTS (gTTS) as secondary fallback.
        Supports multi-language segments and merges them if pydub is available.
        """
        try:
            # Ensure /usr/bin and /usr/local/bin are in PATH so pydub/ffmpeg can be found
            extra_paths = ["/usr/bin", "/usr/local/bin"]
            current_path = os.environ.get("PATH", "")
            for p in extra_paths:
                if p not in current_path:
                    current_path += os.pathsep + p
            os.environ["PATH"] = current_path

            # Load settings
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            settings_path = os.path.join(base_dir, "core", "tts_settings.json")
            tts_engine = "edge"
            google_key = ""
            default_voices = {}
            
            if os.path.exists(settings_path):
                try:
                    with open(settings_path, "r", encoding="utf-8") as sf:
                        config_data = json.load(sf)
                        tts_engine = config_data.get("default_engine", "edge")
                        google_key = config_data.get("google_api_key", "")
                        default_voices = config_data.get("default_voices", {})
                except Exception:
                    pass

            if custom_voices and isinstance(custom_voices, dict):
                default_voices.update(custom_voices)

            clean_lang = (default_lang or "multi").strip().lower()
            if clean_lang not in ("multi", "auto") or bypass_parsing:
                # User declared a single specific language (e.g. en, vi, ja)
                single_match = re.fullmatch(r'\[([a-zA-Z0-9_-]+):\s*([^\]]+)\]', text.strip())
                if single_match:
                    clean_text = single_match.group(2).strip()
                else:
                    clean_text = text.strip()
                segments = [{'text': clean_text, 'lang': clean_lang}]
            else:
                # Multi-language mode: parse bracket tags [vi: ...] [en: ...] or line prefixes
                segments = cls.parse_segments(text, default_lang="vi")

            if not segments:
                return False
                
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            
            # 1. Synthesize all segments to temp files
            temp_files = []
            import tempfile
            
            for i, seg in enumerate(segments):
                if i > 0:
                    await asyncio.sleep(0.25) # Pace requests to avoid rate-limiting
                
                seg_text = seg['text']
                if not seg_text.strip():
                    continue
                    
                lang = seg['lang']
                
                # Create Temp File
                fd, temp_path = tempfile.mkstemp(suffix=f"_{i}.mp3")
                os.close(fd)
                
                success_segment = False
                
                # Determine tag_engine and configured_voice
                if bypass_parsing:
                    is_full_voice = "Neural" in lang or "Wavenet" in lang or len(lang) > 10
                    if is_full_voice:
                        tag_engine = "google" if ("Neural2" in lang or "Wavenet" in lang) else "edge"
                        configured_voice = lang
                    else:
                        tag_engine = "gtts"
                        configured_voice = lang
                else:
                    is_full_voice = "Neural" in lang or "Wavenet" in lang or len(lang) > 10
                    if is_full_voice:
                        tag_engine = "google" if ("Neural2" in lang or "Wavenet" in lang) else "edge"
                        configured_voice = lang
                    else:
                        voice_data = default_voices.get(lang)
                        if isinstance(voice_data, dict):
                            tag_engine = voice_data.get("engine", tts_engine)
                            configured_voice = voice_data.get("voice")
                        else:
                            tag_engine = tts_engine
                            configured_voice = voice_data # it's a string or None
                
                # 1. Google Cloud TTS
                if tag_engine == "google":
                    if not google_key.strip():
                        if bypass_parsing:
                            raise ValueError("Google Cloud API Key is not configured in settings. Cannot test Google Cloud TTS.")
                    else:
                        print(f"\n[TTS GENERATOR] [TRY GOOGLE CLOUD] Attempting Google Cloud TTS for tag '{lang}'...")
                        success_segment = await cls.generate_google_cloud_tts(seg_text, lang, google_key.strip(), temp_path, configured_voice)
                        if not success_segment and bypass_parsing:
                            raise ValueError("Google Cloud TTS synthesis failed. Please check API Key or Voice parameter.")
                    
                # 2. Microsoft Edge TTS
                if not success_segment and (tag_engine == "edge" or (not bypass_parsing and tag_engine == "google")):
                    voice_edge = configured_voice or cls.EDGE_VOICES.get(lang.split('-')[0].lower())
                    if voice_edge:
                        proxy = cls._get_socks5_proxy()
                        # Prefer the configured proxy (WARP): the direct VPS IP is rate-limited for
                        # some voices (vi-VN-HoaiMyNeural). Last attempt goes direct if proxy is down.
                        attempts = [proxy, proxy, None] if proxy else [None, None, None]
                        last_edge_err = None
                        for attempt_no, attempt_proxy in enumerate(attempts, start=1):
                            route = urlparse(attempt_proxy).netloc if attempt_proxy else "direct"
                            print(f"\n[TTS GENERATOR] [TRY EDGE] Attempt {attempt_no}/3 tag '{lang}' voice '{voice_edge}' via {route}...")
                            try:
                                communicate = edge_tts.Communicate(seg_text, voice_edge, proxy=attempt_proxy)
                                await communicate.save(temp_path)
                                if not (os.path.exists(temp_path) and os.path.getsize(temp_path) > 0):
                                    raise IOError("Edge TTS generated an empty file (0 bytes).")
                                success_segment = True
                                log_msg = f"[TTS GENERATOR] [SUCCESS EDGE] Voice: '{voice_edge}' | Tag: '{lang}' | Attempt: {attempt_no} | Route: {route}"
                                print(log_msg)
                                logger.info(log_msg)
                                break
                            except Exception as ee:
                                last_edge_err = ee
                                logger.error(f"[TTS WARNING] Edge TTS attempt {attempt_no}/3 failed for voice '{voice_edge}' via {route}: {ee}")
                                if attempt_no < len(attempts):
                                    await asyncio.sleep(1.5 * attempt_no)
                        if not success_segment and bypass_parsing:
                            raise ValueError(f"Microsoft Edge TTS failed: {last_edge_err}")
                    
                # 3. Google Translate gTTS
                if not success_segment and (tag_engine == "gtts" or not bypass_parsing):
                    gtts_lang = configured_voice if (configured_voice and len(configured_voice) <= 5) else lang.split('-')[0].lower()
                    print(f"[TTS GENERATOR] [TRY GTTS] Attempting Google TTS (gTTS) for tag '{lang}' using lang '{gtts_lang}'...")
                    try:
                        def run_gtts():
                            tts = gTTS(text=seg_text, lang=gtts_lang)
                            tts.save(temp_path)
                        await asyncio.to_thread(run_gtts)
                        success_segment = True
                        log_msg = f"[TTS GENERATOR] [SUCCESS GTTS] Google TTS generated successfully. Lang: '{gtts_lang}'"
                        print(log_msg)
                        logger.info(log_msg)
                    except Exception as ge:
                        logger.error(f"[TTS CRITICAL ERROR] Google TTS failed: {ge}")
                        if os.path.exists(temp_path):
                            os.remove(temp_path)
                        raise ValueError(f"TTS synthesis failed on all available engines for segment '{seg_text[:20]}'. Details: {ge}")
                        
                temp_files.append(temp_path)
                
            if not temp_files:
                return False
                
            # 2. Concatenate
            if len(temp_files) == 1:
                # Only 1 segment, direct copy from temp to final
                import shutil
                shutil.copyfile(temp_files[0], output_path)
                success = True
            else:
                # Merge using pydub
                try:
                    from pydub import AudioSegment
                    
                    # Programmatically search and set standard ffmpeg/ffprobe paths if PATH is restricted on VPS
                    for fpath in ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg.exe"]:
                        if os.path.exists(fpath):
                            AudioSegment.converter = fpath
                            break
                    for fpath in ["/usr/bin/ffprobe", "/usr/local/bin/ffprobe", "/usr/bin/ffprobe.exe"]:
                        if os.path.exists(fpath):
                            AudioSegment.ffprobe = fpath
                            break
                    
                    def concat_task():
                        combined = AudioSegment.empty()
                        pause = AudioSegment.silent(duration=300) # 300ms pause
                        
                        for idx, tf in enumerate(temp_files):
                            if idx > 0:
                                combined += pause
                            combined += AudioSegment.from_file(tf)
                            
                        combined.export(output_path, format="mp3")
                        
                    await asyncio.to_thread(concat_task)
                    success = True
                except Exception as pe:
                    logger.error(f"Pydub concatenation failed (missing ffmpeg), falling back to first segment: {pe}")
                    # Fallback copy first segment
                    import shutil
                    shutil.copyfile(temp_files[0], output_path)
                    success = True
                    
            # 3. Clean up temp files
            for tf in temp_files:
                if os.path.exists(tf):
                    try:
                        os.remove(tf)
                    except:
                        pass
                        
            return success
        except Exception as e:
            logger.error(f"AudioGenerator error: {e}")
            raise e

    @classmethod
    def get_voice_hash(cls, text: str) -> str:
        return hashlib.md5(text.encode('utf-8')).hexdigest()
