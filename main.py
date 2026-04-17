#!./.venv/bin/python3

import sys, sqlite3, time, argparse, json, os, shutil
from telegram.client import Telegram


class RestrictedForwarder:
    def __init__(self, api_id, api_hash, phone, source_name, target_name, read_limit, write_limit):
        self.phone = phone.strip('+')
        self.db_path = f"{self.phone}.sqlite"
        self.session_dir = os.path.abspath(f"sessions/{self.phone}")
        self.temp_dir = os.path.abspath(f"temp_uploads/{self.phone}")

        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)
        os.makedirs(self.temp_dir, exist_ok=True)
        os.makedirs(self.session_dir, exist_ok=True)

        self.conn = sqlite3.connect(self.db_path)
        self.init_db()

        os.environ['TDLIB_USE_IPV6'] = '0'
        self.tg = Telegram(
            api_id=api_id, api_hash=api_hash, phone=phone,
            database_encryption_key='fixed_secret_key_123',
            files_directory=self.session_dir,
            library_path='./libtdjson.dylib',
            device_model="MacBookPro_M_Series",
            system_version="macOS 14.4",
            application_version="1.0.0",
            system_language_code="en"
        )

        # Disable IPv6
        self.tg.call_method('setOption', {
            'name': 'use_ipv6',
            'value': {'@type': 'optionValueBoolean', 'value': False}
        })
        self.tg.login()
        self.tg.call_method('setOption', {
            'name': 'use_ipv6',
            'value': {'@type': 'optionValueBoolean', 'value': False}
        })

        self.source_id = self.get_or_find_chat_id(source_name)
        self.target_id = self.get_or_find_chat_id(target_name)
        self.chat_pair_key = f"{self.source_id}_{self.target_id}"

        print(f"Source ID: {self.source_id}")
        print(f"Target ID: {self.target_id}")

        self.read_limit = read_limit
        self.write_limit = write_limit

    def init_db(self):
        cursor = self.conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS messages (
            source_msg_id INTEGER, target_msg_id INTEGER, chat_pair TEXT,
            raw_json TEXT, PRIMARY KEY (source_msg_id, chat_pair))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS chats (
            title TEXT PRIMARY KEY, chat_id INTEGER)''')
        self.conn.commit()

    def get_or_find_chat_id(self, name):
        cursor = self.conn.cursor()
        cursor.execute('SELECT chat_id FROM chats WHERE title=? OR chat_id=?', (name, name))
        res = cursor.fetchone()
        if res: return res[0]

        try:
            potential_id = int(name)
            ids_to_try = [potential_id]
            if potential_id > 0:
                ids_to_try.append(int(f"-100{potential_id}"))
                ids_to_try.append(-potential_id)
            for cid in ids_to_try:
                r = self.tg.get_chat(cid);
                r.wait()
                if not r.error:
                    title = r.update.get('title', str(cid))
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (title, cid))
                    self.conn.commit();
                    return cid
        except ValueError:
            pass

        print(f"Searching for '{name}' in chat list...")
        offset_order = 2 ** 63 - 1
        offset_chat_id = 0
        while True:
            r = self.tg.get_chats(offset_order=offset_order, offset_chat_id=offset_chat_id, limit=100)
            r.wait()
            if r.error or not r.update or not r.update.get('chat_ids'): break
            for cid in r.update['chat_ids']:
                if str(cid) == name or str(cid).replace("-100", "") == name:
                    c = self.tg.get_chat(cid);
                    c.wait()
                    title = c.update.get('title', str(cid)) if c.update else str(cid)
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (title, cid))
                    self.conn.commit();
                    return cid
                c = self.tg.get_chat(cid);
                c.wait()
                if c.update and c.update.get('title') == name:
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (name, cid))
                    self.conn.commit();
                    return cid
                offset_chat_id = cid
                if c.update and c.update.get('positions'):
                    offset_order = c.update['positions'][0].get('order', 0)
            if len(r.update['chat_ids']) < 100: break
        print(f"Chat '{name}' not found.");
        sys.exit(1)

    def find_latest_msg_id(self):
        r = self.tg.get_chat_history(chat_id=self.source_id, limit=1)
        r.wait()
        if r.update and r.update.get('messages'):
            return r.update['messages'][0]['id']
        return 0

    def wait_for_delivery(self, chat_id, message_id, is_text=False):
        """ Waits until message is actually sent to server """
        timeout = 20 if is_text else 600
        start_time = time.time()
        last_pct = -1
        generic_error_count = 0

        while time.time() - start_time < timeout:
            r = self.tg.call_method('getMessage', {'chat_id': chat_id, 'message_id': message_id})
            r.wait()

            if r.error:
                if isinstance(r.error, dict) and r.error.get('code') == 404:
                    time.sleep(1);
                    continue
                if r.error is True:
                    generic_error_count += 1
                    if generic_error_count > 10: return True
                    time.sleep(1);
                    continue
                print(f"   ❌ Delivery check error {message_id}: {r.error}")
                return False

            msg = r.update
            state = msg.get('sending_state')
            if state is None:
                if last_pct != -1: print(f"\r📤 100% (Completed)            ")
                print(f"   ✅ Delivered {message_id}")
                return True

            stype = state.get('@type')
            if stype == 'messageSendingStateFailed':
                print(f"\n   ❌ Error: {state.get('error')}")
                return False

            if not is_text:
                content = msg.get('content', {})
                file_info = None
                for key in ['video', 'photo', 'animation', 'audio', 'document', 'voice_note', 'video_note']:
                    if key in content:
                        c = content[key]
                        if key == 'photo':
                            file_info = c['sizes'][-1]['photo']
                        elif key == 'video':
                            file_info = c['video']
                        else:
                            file_info = c.get(key.replace('_note', ''), c).get(key, c)
                        if isinstance(file_info, dict) and 'id' in file_info: break

                if file_info and 'id' in file_info:
                    f_res = self.tg.call_method('getFile', {'file_id': file_info['id']})
                    f_res.wait()
                    if not f_res.error:
                        f = f_res.update
                        remote = f.get('remote', {})
                        uploaded = remote.get('uploaded_size', 0)
                        total = f.get('size', 0)
                        if total > 0:
                            pct = int(uploaded * 100 / total)
                            if pct != last_pct:
                                print(f"\r📤 {pct:3d}% ({self._format_size(uploaded)}/{self._format_size(total)})",
                                      end="", flush=True)
                                last_pct = pct

            time.sleep(1)

        print(f"\n   ⏳ Delivery timeout {message_id}")
        return is_text

    def _prepare_temp_file(self, src_msg_id, original_path):
        """ Copies file to temp folder with name linked to message ID """
        if not original_path or not os.path.exists(original_path):
            return None
        size = os.path.getsize(original_path)
        if size == 0:
            return None

        filename = os.path.basename(original_path)
        # Use src_msg_id instead of file_id to guarantee uniqueness in session
        temp_path = os.path.join(self.temp_dir, f"msg_{src_msg_id}_{filename}")

        if not os.path.exists(temp_path) or os.path.getsize(temp_path) != size:
            shutil.copy2(original_path, temp_path)
        return temp_path

    def get_input_file(self, src_msg_id, file_id, timeout=120):
        """ Sequential download with path output and improved progress """
        r = self.tg.call_method('getFile', {'file_id': file_id})
        r.wait()
        if r.error:
            if isinstance(r.error, dict) and r.error.get('code') == 404: return None
            error_msg = r.error_info if hasattr(r, 'error_info') else str(r.error)
            print(f"❌ getFile error for msg {src_msg_id}: {error_msg}")
            return None

        file_info = r.update
        local = file_info.get('local', {})
        path = local.get('path', '')
        total_size = file_info.get('size', 0)
        remote_name = file_info.get('remote', {}).get('unique_id', file_id)

        if local.get('is_completed') and path and os.path.exists(path):
            return self._prepare_temp_file(src_msg_id, path)

        print(f"⬇️ Downloading {remote_name} ({total_size} bytes)")
        self.tg.call_method('downloadFile', {'file_id': file_id, 'priority': 32, 'synchronous': False})

        start = time.time()
        last_pct = -1
        while time.time() - start < timeout:
            r = self.tg.call_method('getFile', {'file_id': file_id})
            r.wait()
            if r.error: break

            f = r.update
            loc = f.get('local', {})
            downloaded = loc.get('downloaded_size', 0)
            cur_path = loc.get('path', path)
            completed = loc.get('is_completed', False)

            if completed or (total_size > 0 and downloaded >= total_size):
                if cur_path and os.path.exists(cur_path):
                    sz = os.path.getsize(cur_path)
                    if total_size == 0 or sz >= total_size * 0.95:
                        return self._prepare_temp_file(src_msg_id, cur_path)
                time.sleep(1);
                continue

            if total_size > 0:
                pct = int(downloaded * 100 / total_size)
                if pct != last_pct:
                    print(f"\r⬇️ {remote_name}: {pct}%", end="", flush=True)
                    last_pct = pct
            time.sleep(0.5)
        return None

    def replicate_message(self, src_msg_id, is_retry=False):
        # IMPORTANT: Always request message anew to ensure file_ids are current for this session
        r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': src_msg_id})
        r.wait()
        if r.error or not r.update:
            print(f"   ❌ Could not get message {src_msg_id}")
            return None

        msg = r.update
        content = msg.get('content', {})
        ctype = content.get('@type')
        print(f"→ Processing {src_msg_id} ({ctype})")

        if not ctype or not ctype.startswith('message'): return None
        skip_types = {'messageChatSetTTL', 'messageCustomService', 'messageGameScore'}
        if ctype in skip_types: return None

        fid = None
        try:
            if ctype == 'messagePhoto':
                fid = content['photo']['sizes'][-1]['photo']['id']
            elif ctype == 'messageVideo':
                fid = content['video']['video']['id']
            elif ctype == 'messageAnimation':
                fid = content['animation']['animation']['id']
            elif ctype == 'messageAudio':
                fid = content['audio']['audio']['id']
            elif ctype == 'messageDocument':
                fid = content['document']['document']['id']
            elif ctype == 'messageSticker':
                fid = content['sticker']['sticker']['id']
            elif ctype == 'messageVoiceNote':
                fid = content['voice_note']['voice']['id']
            elif ctype == 'messageVideoNote':
                fid = content['video_note']['video']['id']
        except:
            pass

        local_path = None
        if fid:
            local_path = self.get_input_file(src_msg_id, fid)
            if not local_path:
                print(f"   ❌ File not received for {src_msg_id}")
                return None

        raw_cap = content.get('caption') or {}
        caption = {'@type': 'formattedText', 'text': raw_cap.get('text', '').strip(),
                   'entities': raw_cap.get('entities') or []}

        if local_path or ctype == 'messageText':
            is_text = (ctype == 'messageText')
            target_id = self.send_file_with_progress(local_path, caption, ctype, content)
            if target_id:
                if self.wait_for_delivery(self.target_id, target_id, is_text=is_text):
                    return target_id
        return None

    def send_file_with_progress(self, local_path, caption, ctype, content):
        if ctype == 'messageText':
            imc = {'@type': 'inputMessageText', 'text': content['text']}
        else:
            file_input = {'@type': 'inputFileLocal', 'path': local_path}
            if ctype == 'messagePhoto':
                imc = {'@type': 'inputMessagePhoto', 'photo': file_input, 'caption': caption}
            elif ctype == 'messageVideo':
                v = content['video']
                imc = {'@type': 'inputMessageVideo', 'video': file_input, 'caption': caption,
                       'width': v.get('width', 0), 'height': v.get('height', 0), 'duration': v.get('duration', 0),
                       'supports_streaming': True}
            elif ctype == 'messageAnimation':
                a = content['animation']
                imc = {'@type': 'inputMessageAnimation', 'animation': file_input, 'caption': caption,
                       'width': a.get('width', 0), 'height': a.get('height', 0), 'duration': a.get('duration', 0)}
            elif ctype == 'messageAudio':
                aud = content['audio']
                imc = {'@type': 'inputMessageAudio', 'audio': file_input, 'caption': caption,
                       'duration': aud.get('duration', 0), 'title': aud.get('title', ''),
                       'performer': aud.get('performer', '')}
            elif ctype == 'messageVoiceNote':
                vn = content['voice_note']
                imc = {'@type': 'inputMessageVoiceNote', 'voice_note': file_input, 'caption': caption,
                       'duration': vn.get('duration', 0), 'waveform': vn.get('waveform', '')}
            elif ctype == 'messageVideoNote':
                vn = content['video_note']
                imc = {'@type': 'inputMessageVideoNote', 'video_note': file_input, 'caption': caption,
                       'duration': vn.get('duration', 0), 'length': vn.get('length', 0)}
            elif ctype == 'messageSticker':
                imc = {'@type': 'inputMessageSticker', 'sticker': file_input}
            else:
                imc = {'@type': 'inputMessageDocument', 'document': file_input, 'caption': caption}

        res = self.tg.call_method('sendMessage', {'chat_id': self.target_id, 'input_message_content': imc})
        res.wait()
        if res.error:
            print(f"❌ sendMessage error: {res.error_info}")
            return None
        return res.update.get('id')

    @staticmethod
    def _format_size(size_bytes):
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / 1024 / 1024:.1f} MB"
        else:
            return f"{size_bytes / 1024 / 1024 / 1024:.1f} GB"

    def read_phase(self):
        if self.read_limit == -1: return
        cursor = self.conn.cursor()
        cursor.execute('SELECT MAX(source_msg_id) FROM messages WHERE chat_pair=?', (self.chat_pair_key,))
        last_id_in_db = cursor.fetchone()[0]
        cursor.execute('SELECT MIN(source_msg_id) FROM messages WHERE chat_pair=?', (self.chat_pair_key,))
        first_id_in_db = cursor.fetchone()[0]

        if not last_id_in_db:
            latest_source_msg_id = self.find_latest_msg_id()
            if not latest_source_msg_id: return
            r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': latest_source_msg_id})
            r.wait()
            if r.update:
                cursor.execute('INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?)',
                               (latest_source_msg_id, 0, self.chat_pair_key, json.dumps(r.update)))
                self.conn.commit()
                last_id_in_db = first_id_in_db = latest_source_msg_id

        print(f"--- READING PHASE ---")
        read_count = 0
        current_last_id = last_id_in_db
        while self.read_limit == 0 or read_count < self.read_limit:
            limit = 100 if self.read_limit == 0 else min(100, self.read_limit - read_count)
            r = self.tg.get_chat_history(chat_id=self.source_id, from_message_id=current_last_id, limit=limit,
                                         offset=-limit)
            r.wait()
            if r.error or not r.update: break
            msgs = [m for m in r.update.get('messages', []) if m['id'] > current_last_id]
            if not msgs: break
            msgs.sort(key=lambda x: x['id'])
            for m in msgs:
                cursor.execute('INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?)',
                               (m['id'], 0, self.chat_pair_key, json.dumps(m)))
                current_last_id = m['id']
                read_count += 1
            self.conn.commit()
            print(f"Read new: {read_count}")

        print(f"--- BACKFILL PHASE ---")
        history_count = 0
        current_first_id = first_id_in_db
        while self.read_limit == 0 or (read_count + history_count) < self.read_limit:
            limit = 100
            r = self.tg.get_chat_history(chat_id=self.source_id, from_message_id=current_first_id, limit=limit,
                                         offset=0)
            r.wait()
            if r.error or not r.update: break
            msgs = [m for m in r.update.get('messages', []) if m['id'] < current_first_id]
            if not msgs: break
            msgs.sort(key=lambda x: x['id'], reverse=True)
            for m in msgs:
                cursor.execute('INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?)',
                               (m['id'], 0, self.chat_pair_key, json.dumps(m)))
                current_first_id = m['id']
                history_count += 1
            self.conn.commit()
            print(f"Backfilled old: {history_count}")

    def write_phase(self):
        if self.write_limit == -1: return
        print(f"--- WRITING PHASE ---")
        cursor = self.conn.cursor()
        cursor.execute(
            'SELECT source_msg_id FROM messages WHERE chat_pair=? AND target_msg_id=0 ORDER BY source_msg_id ASC',
            (self.chat_pair_key,))
        to_send = cursor.fetchall()
        print(f"To send: {len(to_send)}")

        for (src_id,) in to_send:
            target_id = self.replicate_message(src_id)
            if target_id:
                cursor.execute('UPDATE messages SET target_msg_id=? WHERE source_msg_id=? AND chat_pair=?',
                               (target_id, src_id, self.chat_pair_key))
                self.conn.commit()
                print(f"Recorded: {src_id} -> {target_id}")
                time.sleep(1)
            else:
                print(f" Skipped: {src_id}")

    def run(self):
        self.read_phase();
        self.write_phase();
        self.tg.stop()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("api_id", type=int, help="Telegram API ID")
    p.add_argument("api_hash", help="Telegram API Hash")
    p.add_argument("phone", help="Phone number with country code")
    p.add_argument("source", help="Source chat name or ID")
    p.add_argument("target", help="Target chat name or ID")
    p.add_argument("--read-limit", type=int, default=0, help="Max messages to read (0=all)")
    p.add_argument("--write-limit", type=int, default=0, help="Max messages to forward (0=all)")
    args = p.parse_args()

    RestrictedForwarder(
        args.api_id, args.api_hash, args.phone, args.source, args.target,
        args.read_limit, args.write_limit
    ).run()
