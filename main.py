#!./.venv/bin/python3

import sys, sqlite3, time, argparse, json, os, shutil, threading, re
from telegram.client import Telegram


class RestrictedForwarder:
    CHANNEL_MESSAGE_ID_STEP = 1 << 20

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
        print(f"Chat Pair Key: {self.chat_pair_key}")

        self.read_limit = read_limit
        self.write_limit = write_limit

        self._send_lock = threading.Lock()
        self._send_succeeded = {}
        self._send_failed = {}
        self.tg.add_update_handler('updateMessageSendSucceeded', self._on_message_send_succeeded)
        self.tg.add_update_handler('updateMessageSendFailed', self._on_message_send_failed)

    def _on_message_send_succeeded(self, update):
        old_id = update.get('old_message_id')
        msg = update.get('message') or {}
        new_id = msg.get('id')
        if old_id and new_id:
            with self._send_lock:
                self._send_succeeded[old_id] = new_id

    def _on_message_send_failed(self, update):
        old_id = update.get('old_message_id')
        err = update.get('error') or {'message': 'Unknown send failure'}
        if old_id:
            with self._send_lock:
                self._send_failed[old_id] = err

    def init_db(self):
        cursor = self.conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS messages (
            source_msg_id INTEGER, 
            target_msg_id INTEGER DEFAULT 0, 
            chat_pair TEXT,
            raw_json TEXT, 
            media_album_id TEXT DEFAULT '0',
            PRIMARY KEY (source_msg_id, chat_pair))''')

        cursor.execute("PRAGMA table_info(messages)")
        cols = [column[1] for column in cursor.fetchall()]
        if 'media_album_id' not in cols:
            cursor.execute("ALTER TABLE messages ADD COLUMN media_album_id TEXT DEFAULT '0'")
        if 'raw_json' not in cols:
            cursor.execute("ALTER TABLE messages ADD COLUMN raw_json TEXT")

        cursor.execute("UPDATE messages SET target_msg_id = 0 WHERE target_msg_id IS NULL")
        cursor.execute('''CREATE TABLE IF NOT EXISTS chats (
            title TEXT PRIMARY KEY, chat_id INTEGER)''')
        self.conn.commit()

    def store_message(self, msg):
        cursor = self.conn.cursor()
        cursor.execute(
            'INSERT OR IGNORE INTO messages (source_msg_id, target_msg_id, chat_pair, raw_json, media_album_id) VALUES (?, ?, ?, ?, ?)',
            (msg['id'], 0, self.chat_pair_key, json.dumps(msg), str(msg.get('media_album_id', '0')))
        )
        return cursor.rowcount > 0

    def probe_missing_messages(self, start_id, end_id, include_end=False):
        """Probe channel IDs that TDLib history may skip, such as collapsed album items."""
        if end_id <= start_id:
            return 0

        gap = end_id - start_id
        if gap < self.CHANNEL_MESSAGE_ID_STEP:
            return 0

        recovered = 0
        cursor = self.conn.cursor()
        msg_id = start_id + self.CHANNEL_MESSAGE_ID_STEP
        boundary = end_id if include_end else end_id - 1
        while msg_id <= boundary:
            r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': msg_id})
            r.wait()
            if not r.error and r.update:
                cursor.execute(
                    'INSERT OR IGNORE INTO messages (source_msg_id, target_msg_id, chat_pair, raw_json, media_album_id) VALUES (?, ?, ?, ?, ?)',
                    (r.update['id'], 0, self.chat_pair_key, json.dumps(r.update), str(r.update.get('media_album_id', '0')))
                )
                recovered += cursor.rowcount
            msg_id += self.CHANNEL_MESSAGE_ID_STEP

        if recovered:
            self.conn.commit()
            print(f"   Recovered hidden messages in gap: {recovered}")
        return recovered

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
                r = self.tg.get_chat(cid)
                r.wait()
                if not r.error:
                    title = r.update.get('title', str(cid))
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (title, cid))
                    self.conn.commit()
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
                    c = self.tg.get_chat(cid)
                    c.wait()
                    title = c.update.get('title', str(cid)) if c.update else str(cid)
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (title, cid))
                    self.conn.commit()
                    return cid
                c = self.tg.get_chat(cid)
                c.wait()
                if c.update and c.update.get('title') == name:
                    cursor.execute('INSERT OR REPLACE INTO chats VALUES (?, ?)', (name, cid))
                    self.conn.commit()
                    return cid
                offset_chat_id = cid
                if c.update and c.update.get('positions'):
                    offset_order = c.update['positions'][0].get('order', 0)
            if len(r.update['chat_ids']) < 100: break
        print(f"Chat '{name}' not found.")
        sys.exit(1)

    def get_chat_history_with_retries(self, from_message_id=0, limit=100, offset=0, attempts=4, retry_on_empty=False,
                                      label="history"):
        last_response = None
        for attempt in range(1, attempts + 1):
            r = self.tg.get_chat_history(
                chat_id=self.source_id,
                from_message_id=from_message_id,
                limit=limit,
                offset=offset
            )
            r.wait()
            last_response = r

            has_messages = bool(r.update and r.update.get('messages'))
            if not r.error and r.update and (has_messages or not retry_on_empty):
                return r

            if attempt < attempts:
                reason = "empty batch" if not r.error else f"error: {r.error_info if hasattr(r, 'error_info') else r.error}"
                print(f"   ⏳ Retry {label} ({attempt}/{attempts - 1}) after {reason}")
                time.sleep(attempt)

        return last_response

    def find_latest_msg_id(self):
        for attempt in range(3):
            r = self.get_chat_history_with_retries(limit=1, attempts=3, retry_on_empty=True, label="latest")
            if not r.error and r.update and r.update.get('messages'):
                return r.update['messages'][0]['id']
            time.sleep(2)
        return 0

    def open_chat_for_sync(self, warmup_seconds=2):
        res = self.tg.call_method('openChat', {'chat_id': self.source_id})
        res.wait()
        if res.error:
            print(f"   ⚠️ openChat error: {res.error_info}")
            return False

        # Give TDLib a brief moment to subscribe and receive fresh channel updates.
        if warmup_seconds > 0:
            time.sleep(warmup_seconds)
        return True

    def close_chat_after_sync(self):
        res = self.tg.call_method('closeChat', {'chat_id': self.source_id})
        res.wait()
        if res.error:
            print(f"   ⚠️ closeChat error: {res.error_info}")

    def find_text_message_in_target(self, text, attempts=5, limit=20):
        needle = (text or "").strip()
        if not needle:
            return None

        for attempt in range(1, attempts + 1):
            r = self.tg.get_chat_history(chat_id=self.target_id, limit=limit)
            r.wait()
            if not r.error and r.update:
                for msg in r.update.get('messages', []):
                    if not msg.get('is_outgoing'):
                        continue
                    content = msg.get('content', {})
                    if content.get('@type') != 'messageText':
                        continue
                    msg_text = (content.get('text') or {}).get('text', '').strip()
                    if msg_text == needle:
                        return msg.get('id')
            if attempt < attempts:
                time.sleep(attempt)
        return None

    def _pop_send_status(self, message_id):
        with self._send_lock:
            if message_id in self._send_failed:
                return 'failed', self._send_failed.pop(message_id)
            if message_id in self._send_succeeded:
                return 'succeeded', self._send_succeeded.pop(message_id)
        return None, None

    def wait_for_delivery(self, chat_id, message_ids, is_text=False):
        """
        Wait until sent messages are confirmed delivered by Telegram servers.
        Returns (True, {temp_id: server_id}) on full success, or (False, partial_resolved) on failure/timeout.
        """
        if isinstance(message_ids, int):
            message_ids = [message_ids]

        timeout = 30 if is_text else 1800
        post_complete_grace = 120  # seconds to wait for server confirmation after 100% upload

        start_time = time.time()
        delivered_ids = set()
        resolved_ids = {}
        last_uploaded = {}
        known_totals = {}
        final_uploaded = {}
        hundred_percent_since = None

        def extract_file_info(msg):
            content = msg.get("content", {})
            ctype = content.get("@type", "")

            file_obj = None
            if ctype == "messagePhoto":
                sizes = (content.get("photo") or {}).get("sizes") or []
                if sizes:
                    file_obj = sizes[-1].get("photo")
            elif ctype == "messageVideo":
                file_obj = (content.get("video") or {}).get("video")
            elif ctype == "messageAnimation":
                file_obj = (content.get("animation") or {}).get("animation")
            elif ctype == "messageAudio":
                file_obj = (content.get("audio") or {}).get("audio")
            elif ctype == "messageDocument":
                file_obj = (content.get("document") or {}).get("document")
            elif ctype == "messageVoiceNote":
                file_obj = (content.get("voice_note") or {}).get("voice")
            elif ctype == "messageVideoNote":
                file_obj = (content.get("video_note") or {}).get("video")

            if not file_obj:
                return None, 0
            return file_obj.get("id"), file_obj.get("size", 0)

        while time.time() - start_time < timeout:
            total_uploaded = 0
            total_size = 0

            for mid in message_ids:
                if mid in delivered_ids:
                    total_uploaded += final_uploaded.get(mid, 0)
                    total_size += known_totals.get(mid, 0)
                    continue

                status, payload = self._pop_send_status(mid)
                if status == 'failed':
                    print(f"\n❌ Failed {mid}: {payload}")
                    return False, resolved_ids
                if status == 'succeeded':
                    resolved_ids[mid] = payload
                    delivered_ids.add(mid)
                    final_uploaded[mid] = known_totals.get(mid, 0)
                    total_uploaded += final_uploaded[mid]
                    total_size += known_totals.get(mid, 0)
                    continue

                r = self.tg.call_method("getMessage", {
                    "chat_id": chat_id,
                    "message_id": mid
                })
                r.wait()

                if r.error or not r.update:
                    status, payload = self._pop_send_status(mid)
                    if status == 'failed':
                        print(f"\n❌ Failed {mid}: {payload}")
                        return False, resolved_ids
                    if status == 'succeeded':
                        resolved_ids[mid] = payload
                        delivered_ids.add(mid)
                        final_uploaded[mid] = known_totals.get(mid, 0)
                        total_uploaded += final_uploaded[mid]
                        total_size += known_totals.get(mid, 0)
                        continue
                    total_size += known_totals.get(mid, 0)
                    continue

                msg = r.update
                state = msg.get("sending_state")

                # Confirmed delivered on server
                if state is None:
                    resolved_ids[mid] = msg.get("id", mid)
                    delivered_ids.add(mid)
                    if mid in known_totals:
                        final_uploaded[mid] = known_totals[mid]
                    total_uploaded += final_uploaded.get(mid, 0)
                    total_size += known_totals.get(mid, 0)
                    continue

                # Failed
                if state.get("@type") == "messageSendingStateFailed":
                    print(f"\n❌ Failed {mid}: {state.get('error')}")
                    return False, resolved_ids

                # Still sending
                if not is_text:
                    file_id, msg_total = extract_file_info(msg)
                    if file_id:
                        f_res = self.tg.call_method("getFile", {"file_id": file_id})
                        f_res.wait()

                        if not f_res.error and f_res.update:
                            f = f_res.update
                            remote = f.get("remote", {})
                            uploaded = remote.get("uploaded_size", 0)
                            upload_completed = remote.get("is_uploading_completed", False)

                            size = max(
                                f.get("size", 0),
                                f.get("expected_size", 0),
                                msg_total,
                                uploaded
                            )
                            known_totals[mid] = max(known_totals.get(mid, 0), size)

                            if upload_completed and known_totals[mid] > 0:
                                uploaded = known_totals[mid]

                            # Smooth transient zeroes
                            if uploaded == 0 and mid in last_uploaded:
                                uploaded = last_uploaded[mid]
                            else:
                                last_uploaded[mid] = uploaded

                            total_uploaded += uploaded
                            total_size += known_totals[mid]
                    else:
                        total_size += known_totals.get(mid, 0)
                else:
                    total_size += known_totals.get(mid, 0)

            completed = len(delivered_ids)
            total = len(message_ids)
            current_item = min(completed + 1, total)

            if not is_text:
                if total_size > 0:
                    pct = min(100, int(total_uploaded * 100 / total_size))
                    print(
                        f"\r📤 Progress: {current_item}/{total} items. "
                        f"Active: {pct:3d}% "
                        f"({self._format_size(total_uploaded)}/{self._format_size(total_size)})",
                        end="", flush=True
                    )

                    if pct >= 100 and completed < total:
                        if hundred_percent_since is None:
                            hundred_percent_since = time.time()
                        elif time.time() - hundred_percent_since >= post_complete_grace:
                            print(f"\n⚠️ Timed out waiting for server confirmation after 100% upload ({completed}/{total})")
                            return False, resolved_ids
                    else:
                        hundred_percent_since = None
                else:
                    print(f"\r📤 Progress: {current_item}/{total} items...", end="", flush=True)

            if completed == total:
                if not is_text:
                    print(f"\r📤 Progress: {total}/{total} items. (Completed)                            ")
                return True, resolved_ids

            time.sleep(0.5)

        print(f"\n⚠️ Timeout waiting for delivery ({len(delivered_ids)}/{len(message_ids)})")
        return False, resolved_ids

    def _prepare_temp_file(self, src_msg_id, original_path, prefix="msg"):
        """ Copies file to temp folder with unique name and verifies size """
        if not original_path or not os.path.exists(original_path):
            return None

        try:
            size = os.path.getsize(original_path)
            if size == 0:
                print(f"   ⚠️ Source file is empty: {original_path}")
                return None
        except Exception as e:
            print(f"   ❌ Error checking file size: {e}")
            return None

        filename = os.path.basename(original_path)
        temp_path = os.path.abspath(os.path.join(self.temp_dir, f"{prefix}_{src_msg_id}_{filename}"))

        try:
            # Copy only if doesn't exist or size differs
            if not os.path.exists(temp_path) or os.path.getsize(temp_path) != size:
                shutil.copy2(original_path, temp_path)
                # Verify copied file
                if os.path.getsize(temp_path) != size:
                    print(f"   ❌ Verification failed for {temp_path}")
                    return None
            return temp_path
        except Exception as e:
            print(f"   ❌ Error copying file: {e}")
            return None

    @staticmethod
    def _extract_file_ids(msg):
        content = msg.get('content', {})
        ctype = content.get('@type')
        fid = None
        thumb_fid = None
        if ctype == 'messagePhoto':
            sizes = (content.get('photo') or {}).get('sizes') or []
            if sizes:
                fid = (sizes[-1].get('photo') or {}).get('id')
        elif ctype == 'messageVideo':
            v = content.get('video') or {}
            fid = (v.get('video') or {}).get('id')
            thumb = v.get('thumbnail') or {}
            thumb_fid = (thumb.get('file') or {}).get('id')
        elif ctype == 'messageAnimation':
            a = content.get('animation') or {}
            fid = (a.get('animation') or {}).get('id')
            thumb = a.get('thumbnail') or {}
            thumb_fid = (thumb.get('file') or {}).get('id')
        elif ctype == 'messageAudio':
            aud = content.get('audio') or {}
            fid = (aud.get('audio') or {}).get('id')
        elif ctype == 'messageDocument':
            doc = content.get('document') or {}
            fid = (doc.get('document') or {}).get('id')
            thumb = doc.get('thumbnail') or {}
            thumb_fid = (thumb.get('file') or {}).get('id')
        elif ctype == 'messageSticker':
            st = content.get('sticker') or {}
            fid = (st.get('sticker') or {}).get('id')
        elif ctype == 'messageVoiceNote':
            vn = content.get('voice_note') or {}
            fid = (vn.get('voice') or {}).get('id')
        elif ctype == 'messageVideoNote':
            vn = content.get('video_note') or {}
            fid = (vn.get('video') or {}).get('id')
        return fid, thumb_fid

    def _refresh_message_file_id(self, src_msg_id, is_thumbnail=False, force_server_refresh=False):
        if force_server_refresh:
            hist = self.tg.call_method('getChatHistory', {
                'chat_id': self.source_id,
                'from_message_id': src_msg_id,
                'offset': -1,
                'limit': 3
            })
            hist.wait()

        r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': src_msg_id})
        r.wait()
        if r.error or not r.update:
            return None
        fid, thumb_fid = self._extract_file_ids(r.update)
        return thumb_fid if is_thumbnail else fid

    def _start_download_with_retry(self, src_msg_id, file_id, is_thumbnail=False):
        current_file_id = file_id
        for attempt in range(1, 4):
            res = self.tg.call_method('downloadFile', {
                'file_id': current_file_id,
                'priority': 32,
                'offset': 0,
                'limit': 0,
                'synchronous': False
            })
            res.wait()
            if not res.error:
                return current_file_id, True

            err_obj = res.error_info if hasattr(res, 'error_info') else res.error
            err_str = str(err_obj)
            print(f"\n   ⚠️ downloadFile error for msg {src_msg_id} (attempt {attempt}/3): {err_str}")

            m = re.search(r'retry after\s+(\d+)', err_str, re.IGNORECASE)
            if m or '429' in err_str:
                wait_s = min(int(m.group(1)) + 1, 60) if m else 5
                time.sleep(wait_s)
                continue

            refreshed = self._refresh_message_file_id(
                src_msg_id, is_thumbnail=is_thumbnail, force_server_refresh=True
            )
            if refreshed:
                current_file_id = refreshed
            time.sleep(attempt)

        return current_file_id, False

    def get_input_file(self, src_msg_id, file_id, timeout=480, prefix="msg", is_thumbnail=False):
        """ Sequential download with flood-wait backoff, stall recovery, and TDLib completion checks """
        current_file_id = file_id
        r = self.tg.call_method('getFile', {'file_id': current_file_id})
        r.wait()
        if r.error:
            if isinstance(r.error, dict) and r.error.get('code') == 404:
                return None
            error_msg = r.error_info if hasattr(r, 'error_info') else str(r.error)
            print(f"❌ getFile error for msg {src_msg_id}: {error_msg}")
            return None

        file_info = r.update
        local = file_info.get('local', {})
        path = local.get('path', '')
        total_size = max(file_info.get('size', 0), file_info.get('expected_size', 0))
        remote_name = (file_info.get('remote') or {}).get('unique_id') or current_file_id

        if path:
            print(f"⬇️ Downloading {remote_name} ({self._format_size(total_size)}) to {path}")
        else:
            print(f"⬇️ Downloading {remote_name} ({self._format_size(total_size)})")

        # TDLib uses 'is_downloading_completed' in localFile
        if local.get('is_downloading_completed') and path and os.path.exists(path):
            res = self._prepare_temp_file(src_msg_id, path, prefix=prefix)
            if res:
                print(f"   📁 Using cached file: {res}")
                return res

        current_file_id, started = self._start_download_with_retry(
            src_msg_id, current_file_id, is_thumbnail=is_thumbnail
        )
        if not started:
            return None

        stall_timeout = timeout
        max_timeout = timeout if is_thumbnail else max(timeout, 3600)
        # Allow TDLib's internal NetQueryDelayer (~60-70s for FLOOD_WAIT) to finish before intervening
        active_stall_interval = 20 if is_thumbnail else 90
        backoff_schedule = (2, 5, 10, 15) if is_thumbnail else (12, 25, 45, 60)

        start = time.time()
        last_progress_time = start
        last_recovery_time = start
        inactive_since = None
        last_progress_bytes = -1
        last_pct = -1
        last_printed_bytes = -1
        recoveries = 0

        while time.time() - start < max_timeout:
            r = self.tg.call_method('getFile', {'file_id': current_file_id})
            r.wait()
            if r.error or not r.update:
                err_msg = r.error_info if hasattr(r, 'error_info') else r.error
                print(f"\n❌ getFile error during download for msg {src_msg_id}: {err_msg}")
                break

            f = r.update
            total_size = max(total_size, f.get('size', 0), f.get('expected_size', 0))
            loc = f.get('local', {})
            downloaded = loc.get('downloaded_size', 0)
            prefix_size = loc.get('downloaded_prefix_size', 0)
            cur_path = loc.get('path', '') or path
            completed = loc.get('is_downloading_completed', False)
            is_active = loc.get('is_downloading_active', False)
            can_download = loc.get('can_be_downloaded', True)

            if completed:
                if cur_path and os.path.exists(cur_path):
                    res = self._prepare_temp_file(src_msg_id, cur_path, prefix=prefix)
                    if res:
                        print(f"\n   📁 Saved to: {res}")
                        return res
                # Completed flag set but file path missing/unreadable; reset and re-download
                recoveries += 1
                if recoveries > 3:
                    print(f"\n❌ Completed file unreadable for msg {src_msg_id}: {cur_path}")
                    return None
                self.tg.call_method('cancelDownloadFile', {'file_id': current_file_id, 'only_if_pending': False}).wait()
                self.tg.call_method('deleteFile', {'file_id': current_file_id}).wait()
                refreshed = self._refresh_message_file_id(
                    src_msg_id, is_thumbnail=is_thumbnail, force_server_refresh=True
                )
                if refreshed:
                    current_file_id = refreshed
                current_file_id, started = self._start_download_with_retry(
                    src_msg_id, current_file_id, is_thumbnail=is_thumbnail
                )
                if not started:
                    return None
                last_recovery_time = time.time()
                time.sleep(1)
                continue

            progress_bytes = max(downloaded, prefix_size)
            now = time.time()
            if progress_bytes > last_progress_bytes:
                last_progress_bytes = progress_bytes
                last_progress_time = now
                recoveries = 0

            if total_size > 0:
                pct = min(100, int(downloaded * 100 / total_size))
                if pct != last_pct:
                    print(
                        f"\r⬇️ {remote_name}: {pct:3d}%  ({self._format_size(downloaded)}/{self._format_size(total_size)})",
                        end="", flush=True)
                    last_pct = pct
            elif downloaded != last_printed_bytes:
                print(
                    f"\r⬇️ {remote_name}: {self._format_size(downloaded)} downloaded",
                    end="", flush=True)
                last_printed_bytes = downloaded

            if is_active:
                inactive_since = None
            elif inactive_since is None:
                inactive_since = now

            stall_elapsed = now - last_progress_time
            if stall_elapsed >= stall_timeout:
                print(
                    f"\n⚠️ Download stalled for msg {src_msg_id} after {int(stall_elapsed)}s "
                    f"({self._format_size(downloaded)}/{self._format_size(total_size)}, "
                    f"active={is_active}, can_download={can_download})"
                )
                return None

            inactive_long_enough = inactive_since is not None and (now - inactive_since >= 3)
            active_stalled = is_active and (now - last_recovery_time >= active_stall_interval) and (stall_elapsed >= active_stall_interval)

            if (not can_download) or inactive_long_enough or active_stalled:
                if now - last_recovery_time >= 5:
                    recoveries += 1
                    if recoveries > 4:
                        print(
                            f"\n⚠️ Giving up download for msg {src_msg_id} after {recoveries - 1} recovery attempts "
                            f"({self._format_size(downloaded)}/{self._format_size(total_size)}, "
                            f"active={is_active}, can_download={can_download})"
                        )
                        return None

                    cooldown = backoff_schedule[min(recoveries - 1, len(backoff_schedule) - 1)]
                    print(
                        f"\n   🔄 Recovering download for msg {src_msg_id} (attempt {recoveries}/4, "
                        f"{self._format_size(downloaded)}/{self._format_size(total_size)}, "
                        f"active={is_active}); cooling down {cooldown}s..."
                    )
                    self.tg.call_method('cancelDownloadFile', {
                        'file_id': current_file_id,
                        'only_if_pending': False
                    }).wait()

                    # Clear partial TDLib cache only if bytes were written and either stuck at 100% or failing repeatedly
                    if downloaded > 0 and (recoveries >= 3 or (total_size > 0 and downloaded >= total_size)):
                        self.tg.call_method('deleteFile', {'file_id': current_file_id}).wait()
                        last_progress_bytes = -1

                    time.sleep(cooldown)

                    refreshed = self._refresh_message_file_id(
                        src_msg_id, is_thumbnail=is_thumbnail, force_server_refresh=True
                    )
                    if refreshed:
                        current_file_id = refreshed

                    current_file_id, started = self._start_download_with_retry(
                        src_msg_id, current_file_id, is_thumbnail=is_thumbnail
                    )
                    if not started:
                        return None
                    last_recovery_time = time.time()
                    inactive_since = None

            time.sleep(0.5)

        print(f"\n⚠️ Download max timeout reached for msg {src_msg_id}")
        return None

    def _build_message_content_with_status(self, src_msg_id, skip_download=False):
        """ Re-fetches message and prepares (status, inputMessageContent) """
        r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': src_msg_id})
        r.wait()
        if r.error or not r.update:
            err_code = r.error.get('code') if isinstance(r.error, dict) else None
            if err_code == 404:
                return 'skip', None
            return 'download_failed', None

        msg = r.update
        content = msg.get('content', {})
        ctype = content.get('@type')

        if not ctype or not ctype.startswith('message'):
            return 'skip', None
        skip_types = {'messageChatSetTTL', 'messageCustomService', 'messageGameScore'}
        if ctype in skip_types:
            return 'skip', None

        fid, thumb_fid = self._extract_file_ids(msg)

        local_path = None
        if fid and not skip_download:
            local_path = self.get_input_file(src_msg_id, fid, is_thumbnail=False)
            if not local_path:
                return 'download_failed', None

        thumb_path = None
        if thumb_fid and not skip_download:
            # Short timeout for thumbnail (optional)
            thumb_path = self.get_input_file(src_msg_id, thumb_fid, timeout=30, prefix="thumb", is_thumbnail=True)

        raw_cap = content.get('caption') or {}
        caption = {'@type': 'formattedText', 'text': raw_cap.get('text', '').strip(),
                   'entities': raw_cap.get('entities') or []}

        if ctype == 'messageText':
            return 'ok', {'@type': 'inputMessageText', 'text': content['text']}

        if not local_path and not skip_download:
            return 'skip', None

        file_input = {'@type': 'inputFileLocal', 'path': local_path} if local_path else None
        thumb_input = {'@type': 'inputThumbnail',
                       'thumbnail': {'@type': 'inputFileLocal', 'path': thumb_path}} if thumb_path else None

        if ctype == 'messagePhoto':
            return 'ok', {'@type': 'inputMessagePhoto', 'photo': file_input, 'caption': caption}
        if ctype == 'messageVideo':
            v = content['video']
            return 'ok', {
                '@type': 'inputMessageVideo', 'video': file_input, 'caption': caption,
                'thumbnail': thumb_input,
                'width': v.get('width', 0), 'height': v.get('height', 0), 'duration': v.get('duration', 0),
                'supports_streaming': True
            }
        if ctype == 'messageAnimation':
            a = content['animation']
            return 'ok', {
                '@type': 'inputMessageAnimation', 'animation': file_input, 'caption': caption,
                'thumbnail': thumb_input,
                'width': a.get('width', 0), 'height': a.get('height', 0), 'duration': a.get('duration', 0)
            }
        if ctype == 'messageAudio':
            aud = content['audio']
            return 'ok', {'@type': 'inputMessageAudio', 'audio': file_input, 'caption': caption,
                    'duration': aud.get('duration', 0), 'title': aud.get('title', ''),
                    'performer': aud.get('performer', '')}
        if ctype == 'messageVoiceNote':
            vn = content['voice_note']
            return 'ok', {'@type': 'inputMessageVoiceNote', 'voice_note': file_input, 'caption': caption,
                    'duration': vn.get('duration', 0), 'waveform': vn.get('waveform', '')}
        if ctype == 'messageVideoNote':
            vn = content['video_note']
            return 'ok', {'@type': 'inputMessageVideoNote', 'video_note': file_input, 'caption': caption,
                    'duration': vn.get('duration', 0), 'length': vn.get('length', 0)}
        if ctype == 'messageSticker':
            return 'ok', {'@type': 'inputMessageSticker', 'sticker': file_input}
        return 'ok', {'@type': 'inputMessageDocument', 'document': file_input, 'thumbnail': thumb_input, 'caption': caption}

    def build_message_content(self, src_msg_id, skip_download=False):
        """ Re-fetches message and prepares inputMessageContent including thumbnails """
        _, imc = self._build_message_content_with_status(src_msg_id, skip_download=skip_download)
        return imc

    def replicate_message(self, src_msg_id):
        r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': src_msg_id})
        r.wait()
        if r.error or not r.update:
            return None
        ctype = r.update.get('content', {}).get('@type', 'unknown')
        print(f"→ Processing {src_msg_id} ({ctype})")

        imc = self.build_message_content(src_msg_id)
        if not imc:
            return None

        res = self.tg.call_method('sendMessage', {
            'chat_id': self.target_id,
            'input_message_content': imc
        })
        res.wait()
        if res.error:
            print(f"❌ sendMessage error: {res.error_info}")
            return None

        target_id = res.update.get('id')
        ok, resolved = self.wait_for_delivery(self.target_id, target_id, is_text=(imc['@type'] == 'inputMessageText'))
        if ok:
            final_target_id = resolved.get(target_id, target_id)
            cursor = self.conn.cursor()
            cursor.execute(
                'UPDATE messages SET target_msg_id = ? WHERE source_msg_id = ? AND chat_pair = ?',
                (final_target_id, src_msg_id, self.chat_pair_key)
            )
            self.conn.commit()
            print(f"   ✅ Recorded: {src_msg_id} -> {final_target_id}")
            return final_target_id

        if imc['@type'] == 'inputMessageText':
            text_value = ((imc.get('text') or {}).get('text') or '').strip()
            resolved_target_id = self.find_text_message_in_target(text_value)
            if resolved_target_id:
                cursor = self.conn.cursor()
                cursor.execute(
                    'UPDATE messages SET target_msg_id = ? WHERE source_msg_id = ? AND chat_pair = ?',
                    (resolved_target_id, src_msg_id, self.chat_pair_key)
                )
                self.conn.commit()
                print(f"   ✅ Resolved text send: {src_msg_id} -> {resolved_target_id}")
                return resolved_target_id
        return None

    def send_album(self, src_ids):
        print(f"📚 Sending album of {len(src_ids)} items")

        items = []
        sent_src_ids = []
        skipped_src_ids = []
        album_caption = None
        for sid in src_ids:
            r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': sid})
            r.wait()
            ctype = r.update.get('content', {}).get('@type', 'unknown') if not r.error and r.update else "unknown"
            print(f"→ Processing {sid} ({ctype}) [Album member]")

            status, imc = self._build_message_content_with_status(sid)
            if status == 'download_failed':
                print(f"❌ Aborting album: failed to download item {sid} (will not send partial album)")
                return None
            if status == 'skip' or not imc:
                print(f"   ⚠️ Skipping unavailable/unsupported album item {sid}")
                skipped_src_ids.append(sid)
                continue

            if 'caption' in imc:
                caption = imc.get('caption') or {'@type': 'formattedText', 'text': '', 'entities': []}
                if not album_caption and caption.get('text', '').strip():
                    album_caption = {
                        '@type': 'formattedText',
                        'text': caption.get('text', ''),
                        'entities': caption.get('entities') or []
                    }
                imc['caption'] = {'@type': 'formattedText', 'text': '', 'entities': []}
            items.append(imc)
            sent_src_ids.append(sid)

        if not items:
            if skipped_src_ids:
                cursor = self.conn.cursor()
                for sid in skipped_src_ids:
                    cursor.execute(
                        'UPDATE messages SET target_msg_id = -1 WHERE source_msg_id = ? AND chat_pair = ?',
                        (sid, self.chat_pair_key)
                    )
                self.conn.commit()
            print("❌ No valid items to send in album")
            return None

        if album_caption and 'caption' in items[0]:
            items[0]['caption'] = album_caption

        res = self.tg.call_method('sendMessageAlbum', {
            'chat_id': self.target_id,
            'input_message_contents': items
        })
        res.wait()
        if res.error:
            print(f"❌ sendMessageAlbum error: {res.error_info}")
            return None

        msgs = res.update.get('messages', [])
        if not msgs:
            print("❌ sendMessageAlbum returned no messages")
            return None

        if len(msgs) != len(sent_src_ids):
            print(f"⚠️ Mismatch: sent {len(sent_src_ids)} items, received {len(msgs)} messages")

        target_ids = [m['id'] for m in msgs]
        ok, resolved = self.wait_for_delivery(self.target_id, target_ids)
        if not ok:
            cleanup_ids = list(dict.fromkeys(list(resolved.values()) + target_ids))
            if cleanup_ids:
                print(f"♻️ Cleaning up {len(cleanup_ids)} failed/partial album messages")
                self.delete_target_messages(cleanup_ids)
            return None

        cursor = self.conn.cursor()
        first_real_id = resolved.get(msgs[0]['id'], msgs[0]['id'])
        for idx, sid in enumerate(sent_src_ids):
            temp_tid = msgs[idx]['id'] if idx < len(msgs) else msgs[-1]['id']
            tid = resolved.get(temp_tid, temp_tid)
            cursor.execute(
                'UPDATE messages SET target_msg_id = ? WHERE source_msg_id = ? AND chat_pair = ?',
                (tid, sid, self.chat_pair_key)
            )
            print(f"   ✅ Recorded: {sid} -> {tid}")
        for sid in skipped_src_ids:
            cursor.execute(
                'UPDATE messages SET target_msg_id = -1 WHERE source_msg_id = ? AND chat_pair = ?',
                (sid, self.chat_pair_key)
            )
        self.conn.commit()
        return first_real_id

    def delete_target_messages(self, message_ids):
        message_ids = list(dict.fromkeys(mid for mid in (message_ids or []) if mid and mid > 0))
        if not message_ids:
            return True

        res = self.tg.call_method('deleteMessages', {
            'chat_id': self.target_id,
            'message_ids': message_ids,
            'revoke': True
        })
        res.wait()
        if res.error:
            print(f"❌ deleteMessages error: {res.error_info}")
            return False
        return True

    @staticmethod
    def _format_size(size_bytes):
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        else:
            return f"{size_bytes / 1024 / 1024:.1f} MB"

    def read_phase(self):
        if self.read_limit == -1: return
        cursor = self.conn.cursor()
        cursor.execute('SELECT MAX(source_msg_id), MIN(source_msg_id) FROM messages WHERE chat_pair=?',
                       (self.chat_pair_key,))
        row = cursor.fetchone()
        last_id, first_id = row if row and row[0] else (None, None)

        if not last_id:
            last_id = self.find_latest_msg_id()
            if not last_id:
                print("   ⚠️ Source chat appears empty or inaccessible.")
                return
            r = self.tg.call_method('getMessage', {'chat_id': self.source_id, 'message_id': last_id})
            r.wait()
            if not r.error:
                self.store_message(r.update)
                self.conn.commit()
                first_id = last_id
                print(f"   Initialized DB with latest message: {last_id}")

        print(f"--- READING PHASE ---")
        latest_visible_id = self.find_latest_msg_id()
        if latest_visible_id and latest_visible_id > last_id:
            recovered_now = self.probe_missing_messages(last_id, latest_visible_id, include_end=True)
            if recovered_now:
                read_count = recovered_now
                last_id = max(last_id, latest_visible_id)
                print(f"   Head recovery found: {recovered_now}")
            else:
                read_count = 0
        else:
            read_count = 0

        # TDLib history is returned newest -> oldest. To find unseen messages,
        # walk backward from the current chat head until we reach the latest ID
        # already stored in SQLite.
        history_cursor = 0
        reached_known_boundary = False
        while (self.read_limit == 0 or read_count < self.read_limit) and not reached_known_boundary:
            limit = 100 if self.read_limit == 0 else min(100, self.read_limit - read_count)
            r = self.get_chat_history_with_retries(
                from_message_id=history_cursor,
                limit=limit,
                attempts=4,
                retry_on_empty=(history_cursor == 0),
                label="read"
            )
            if r.error or not r.update:
                break

            batch = r.update.get('messages', [])
            if not batch:
                break

            new_msgs = [m for m in batch if m['id'] > last_id]
            highest_seen_id = last_id
            for m in sorted(new_msgs, key=lambda x: x['id']):
                if m['id'] > highest_seen_id + self.CHANNEL_MESSAGE_ID_STEP:
                    read_count += self.probe_missing_messages(highest_seen_id, m['id'])

                if self.store_message(m):
                    read_count += 1
                highest_seen_id = max(highest_seen_id, m['id'])

            if new_msgs:
                self.conn.commit()
                print(f"   Read new: {read_count}")

            # If this batch contains any already-known message, we've reached the boundary.
            if any(m['id'] <= last_id for m in batch):
                reached_known_boundary = True
                break

            if len(batch) < limit:
                break

            oldest_in_batch = min(m['id'] for m in batch)
            if oldest_in_batch == history_cursor:
                break
            history_cursor = oldest_in_batch

        print(f"--- BACKFILL PHASE ---")
        hist_count, cur_first = 0, first_id
        while self.read_limit == 0 or (read_count + hist_count) < self.read_limit:
            limit = 100
            r = self.get_chat_history_with_retries(
                from_message_id=cur_first,
                limit=limit,
                offset=0,
                attempts=3,
                retry_on_empty=False,
                label="backfill"
            )
            if r.error or not r.update: break
            msgs = sorted([m for m in r.update.get('messages', []) if m['id'] < cur_first], key=lambda x: x['id'],
                          reverse=True)
            if not msgs: break
            for m in msgs:
                cursor.execute(
                    'INSERT OR IGNORE INTO messages (source_msg_id, target_msg_id, chat_pair, raw_json, media_album_id) VALUES (?, ?, ?, ?, ?)',
                    (m['id'], 0, self.chat_pair_key, json.dumps(m), str(m.get('media_album_id', '0'))))
                cur_first, hist_count = m['id'], hist_count + 1
            self.conn.commit()
            print(f"   Backfilled old: {hist_count}")

    def write_phase(self):
        if self.write_limit == -1:
            return
        print(f"--- WRITING PHASE (Limit: {self.write_limit}) ---")
        cursor = self.conn.cursor()
        cursor.execute(
            'SELECT source_msg_id, raw_json FROM messages WHERE chat_pair=? AND target_msg_id=0 ORDER BY source_msg_id ASC',
            (self.chat_pair_key,)
        )
        rows = cursor.fetchall()
        print(f"Unsent messages in DB: {len(rows)}")

        sent_count = 0
        processed_albums = set()
        i = 0
        while i < len(rows) and (self.write_limit == 0 or sent_count < self.write_limit):
            src_id, raw_json = rows[i]
            msg = json.loads(raw_json)

            ctype = msg.get('content', {}).get('@type', '')
            if not ctype.startswith('message') or ctype in ('messageChatSetTTL', 'messageCustomService', 'messageGameScore', 'messageSupergroupChatCreate', 'messageChatJoinByLink', 'messageChatAddMembers', 'messageChatDeleteMember', 'messagePinMessage', 'messagePoll', 'messageWebAppDataSent', 'messageWebAppDataReceived'):
                print(f"   ⏭️ Skipping system/unsupported message {src_id} ({ctype})")
                cursor.execute('UPDATE messages SET target_msg_id = -1 WHERE source_msg_id = ? AND chat_pair = ?', (src_id, self.chat_pair_key))
                self.conn.commit()
                i += 1
                continue

            album_id = str(msg.get("media_album_id", "0"))

            if album_id != "0":
                j = i + 1
                while j < len(rows):
                    _, next_raw = rows[j]
                    next_msg = json.loads(next_raw)
                    next_album = str(next_msg.get("media_album_id", "0"))
                    if next_album == album_id:
                        j += 1
                    else:
                        break

                if album_id in processed_albums:
                    i = j
                    continue
                processed_albums.add(album_id)

                cursor.execute(
                    'SELECT source_msg_id, target_msg_id FROM messages WHERE chat_pair=? AND media_album_id=? ORDER BY source_msg_id ASC',
                    (self.chat_pair_key, album_id)
                )
                album_rows = cursor.fetchall()
                full_group = [sid for sid, tid in album_rows if tid >= 0]
                sent_target_ids = list(dict.fromkeys(tid for _, tid in album_rows if tid > 0))
                unsent_group = [sid for sid, tid in album_rows if tid == 0]

                if sent_target_ids and unsent_group:
                    print(f"♻️ Partial album {album_id}: deleting {len(sent_target_ids)} sent items and retrying full album")
                    if not self.delete_target_messages(sent_target_ids):
                        i = j
                        continue
                    cursor.execute(
                        'UPDATE messages SET target_msg_id = 0 WHERE chat_pair=? AND media_album_id=? AND target_msg_id > 0',
                        (self.chat_pair_key, album_id)
                    )
                    self.conn.commit()
                    group = full_group
                else:
                    group = unsent_group

                print(f"📚 Album {album_id}: {len(group)} items")

                if self.send_album(group):
                    sent_count += 1

                i = j
            else:
                if self.replicate_message(src_id):
                    sent_count += 1
                i += 1
            time.sleep(1)

    def run(self):
        opened_for_sync = False
        try:
            opened_for_sync = self.open_chat_for_sync()
            self.read_phase()
            self.write_phase()
        finally:
            if opened_for_sync:
                self.close_chat_after_sync()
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
    RestrictedForwarder(args.api_id, args.api_hash, args.phone, args.source, args.target, args.read_limit,
                        args.write_limit).run()
