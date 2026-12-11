# 디스코드 채팅으로 감시 목록을 관리하는 봇
# - 알림이 오는 채널에서, 서버 주인(내 계정)이 보낸 '!명령'만 따름
# - 관리 프로그램(manage.py)의 메뉴를 그대로 재사용: 화면에 찍던 글은 디스코드로 보내고, 입력은 디스코드 답장으로 받음
# - 바뀐 설정은 GitHub API로 config.json에 올림 → 서버/휴대폰이 5분 안에 자동 적용
# - 디스코드와는 '게이트웨이'(계속 연결된 소켓)로 통신: 몇 초마다 묻는 방식보다 데이터를 훨씬 적게 씀
import base64
import builtins
import hashlib
import hmac
import json
import os
import queue
import random
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse

from common import (SECRET_PATH, get_webhook_url, http_request, load_json, save_json,
                    save_log_info, save_log_error, send_discord)

API = "https://discord.com/api/v10"
BOT_UA = "DiscordBot (https://github.com/sfdahbfga/movie-open-alert, 1.0)"
GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
INTENTS = (1 << 9) | (1 << 15)   # 서버 메시지 + 메시지 내용(Message Content Intent)
SESSION_TIMEOUT = 600            # 10분 동안 답이 없으면 하던 작업 취소
EMPTY_ANSWERS = (".", "。", "-", "엔터", "그대로", "ㅇ", "ㅇㅇ")   # '그냥 엔터'로 취급할 답

HELP_COMMANDS = ("!", "!?", "!도움", "!도움말", "!명령", "!명령어", "!help", "!h")
HELP = """📋 **알리미 명령어** (이 채널에서 보내세요)
`!명령어` 이 목록 다시 보기 (`!도움`, `!?`도 같아요)
`!목록` 등록된 감시 보기
`!삭제` 감시 삭제
`!cgv` `!메가박스` `!롯데` 예매 오픈 감시 추가
`!빈자리` 빈자리 감시 추가
`!쿠폰` 쿠폰 취소분 감시 추가
`!취소` 하던 작업 취소 (작업 중에 `0`을 보내도 취소)
작업 중에는 봇이 묻는 대로 번호나 글자를 그냥 보내면 돼요.
기본값 그대로 쓰기(PC에서 엔터 치던 곳)는 마침표 `.` 를 보내세요."""


##################################################
# 토큰을 휴대폰에 안전하게 전달하기
# PC 관리 프로그램이 토큰을 '웹후크 주소'로 암호화해서 웹후크로 디스코드에 올리고,
# 휴대폰이 그 메시지를 웹후크로 읽어 간 뒤 지움. (토큰이 GitHub에는 절대 올라가지 않음)

def _keys(webhook_url):
    base = webhook_url.strip().encode("utf-8")
    return hashlib.sha256(b"enc|" + base).digest(), hashlib.sha256(b"mac|" + base).digest()


def _stream(key, nonce, n):
    out = b""
    counter = 0
    while len(out) < n:
        out += hmac.new(key, nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        counter += 1
    return out[:n]


def seal(data, webhook_url):
    k_enc, k_mac = _keys(webhook_url)
    plain = json.dumps(data).encode("utf-8")
    nonce = os.urandom(16)
    cipher = bytes(a ^ b for a, b in zip(plain, _stream(k_enc, nonce, len(plain))))
    tag = hmac.new(k_mac, nonce + cipher, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + cipher).decode("ascii")


def unseal(text, webhook_url):
    k_enc, k_mac = _keys(webhook_url)
    raw = base64.urlsafe_b64decode(text.strip().encode("ascii"))
    nonce, tag, cipher = raw[:16], raw[16:32], raw[32:]
    if not hmac.compare_digest(tag, hmac.new(k_mac, nonce + cipher, hashlib.sha256).digest()[:16]):
        raise ValueError("암호를 풀 수 없음 (웹후크 주소가 다름)")
    return json.loads(bytes(a ^ b for a, b in zip(cipher, _stream(k_enc, nonce, len(cipher)))))


DROP_TITLE = "🔐 디스코드 봇 연결 정보 (휴대폰이 받아 가면 자동으로 지워져요)"


def post_secret_drop(data):
    """PC에서 사용: 암호화한 토큰을 웹후크로 올리고 메시지 번호를 돌려줌"""
    url = get_webhook_url()
    body = http_request(url + "?wait=true", json_body={"content": f"{DROP_TITLE}\n`{seal(data, url)}`"})
    return json.loads(body)["id"]


def apply_secret_drop(config, role):
    """봇 담당 기기에서만: 전달된 토큰을 받아 secret.json에 저장하고 메시지를 지움. 새로 받았으면 True"""
    drop = config.get("bot_secret_drop") or {}
    secret = load_json(SECRET_PATH, {})
    bot_device = drop.get("device") or config.get("bot_device", "phone")
    if role != bot_device:
        # 봇 담당이 아닌 기기(오라클 서버 등)는 받지 않음. 예전 버전이 잘못 받아 둔 토큰이 있으면 지움
        if any(k in secret for k in ("discord_bot_token", "github_token")):
            for k in ("discord_bot_token", "github_token", "bot_drop_applied"):
                secret.pop(k, None)
            save_json(SECRET_PATH, secret)
            save_log_info("[봇] 이 기기는 봇 담당이 아니라서 받아 둔 봇 토큰을 지웠어요")
        return False
    if not drop.get("id") or secret.get("bot_drop_applied") == drop["id"]:
        return False
    url = get_webhook_url()
    msg_url = f"{url}/messages/{drop['id']}"
    try:
        msg = json.loads(http_request(msg_url))
        sealed = msg["content"].split("`")[1]
        data = unseal(sealed, url)
    except Exception as e:
        save_log_error(f"[봇] 연결 정보를 받지 못함: {e}")
        send_discord(f"⚠️ 디스코드 봇 연결 정보를 받지 못했어요: {e}\n관리 프로그램의 '디스코드 봇 연결'을 다시 해 주세요.")
        secret["bot_drop_applied"] = drop["id"]   # 같은 실패를 계속 반복하지 않게
        save_json(SECRET_PATH, secret)
        return False
    secret.update({k: v for k, v in data.items() if k in ("discord_bot_token", "github_token")})
    secret["bot_drop_applied"] = drop["id"]
    save_json(SECRET_PATH, secret)
    try:
        http_request(msg_url, method="DELETE")
    except Exception:
        pass
    save_log_info("[봇] 디스코드 봇 연결 정보를 받았어요", True)
    return True


##################################################
# 디스코드 REST

def discord_api(path, token, method="GET", body=None, retry=True):
    headers = {"Authorization": f"Bot {token}", "User-Agent": BOT_UA}
    try:
        raw = http_request(API + path, json_body=body, headers=headers, method=method, timeout=20)
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 429 and retry:   # 너무 자주 보냄 → 기다렸다가 한 번 더
            try:
                wait = float(json.loads(e.read().decode()).get("retry_after", 2))
            except Exception:
                wait = 2
            time.sleep(min(wait, 30))
            return discord_api(path, token, method, body, retry=False)
        raise


def webhook_info():
    """웹후크가 붙은 채널/서버 번호"""
    return json.loads(http_request(get_webhook_url()))


##################################################
# GitHub의 config.json 읽기/올리기

class GitHubConfig:
    def __init__(self, repo, token, branch="main"):
        self.url = f"https://api.github.com/repos/{repo}/contents/config.json"
        self.branch = branch
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "movie-open-alert-bot"}

    def get(self):
        data = json.loads(http_request(self.url, params={"ref": self.branch}, headers=self.headers))
        return json.loads(base64.b64decode(data["content"]).decode("utf-8")), data["sha"]

    def put(self, config, sha, message):
        text = json.dumps(config, ensure_ascii=False, indent=2) + "\n"   # common.save_json과 같은 모양
        body = {"message": message, "branch": self.branch, "sha": sha,
                "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
        return json.loads(http_request(self.url, json_body=body, headers=self.headers, method="PUT"))


##################################################
# 관리 메뉴를 디스코드에서 돌리기 (print → 디스코드, input → 답장 기다리기)

_SESSIONS = {}          # 스레드 번호 → 진행 중인 작업
_orig_print = builtins.print
_orig_input = builtins.input


def _print(*args, sep=" ", end="\n", file=None, flush=False):
    s = _SESSIONS.get(threading.get_ident())
    if s is not None and file in (None, sys.stdout):
        s.out.append(sep.join(str(a) for a in args) + end)
    else:
        _orig_print(*args, sep=sep, end=end, file=file, flush=flush)


def _input(prompt=""):
    s = _SESSIONS.get(threading.get_ident())
    if s is None:
        return _orig_input(prompt)
    s.out.append(str(prompt))
    s.flush()
    try:
        answer = s.answers.get(timeout=SESSION_TIMEOUT)
    except queue.Empty:
        s.timed_out = True
        answer = "0"
    # 디스코드는 빈 메시지를 못 보내서, 마침표(.) 같은 걸 '그냥 엔터'로 취급
    if answer.strip() in EMPTY_ANSWERS:
        answer = ""
    return answer


class Session(threading.Thread):
    def __init__(self, bot, title, func):
        super().__init__(daemon=True)
        self.bot, self.title, self.func = bot, title, func
        self.out = []
        self.answers = queue.Queue()
        self.timed_out = False
        self.new_config = None

    def flush(self):
        text = "".join(self.out).strip("\n")
        # 관리 프로그램의 '엔터' 안내를 디스코드에 맞게 바꿔서 보여줌
        text = text.replace("그냥 엔터", "마침표(.)").replace("엔터", "마침표(.)")
        self.out.clear()
        if text.strip():
            self.bot.say_block(text)

    def run(self):
        import manage
        _SESSIONS[threading.get_ident()] = self
        try:
            config, sha = self.bot.github.get()   # 항상 GitHub의 최신 설정에서 시작

            def save_config(cfg):
                self.new_config = json.loads(json.dumps(cfg, ensure_ascii=False))

            def push_config(message):
                if self.new_config is None:
                    print("ℹ 바뀐 내용이 없어요.")
                    return
                try:
                    self.bot.github.put(self.new_config, sha, f"[디스코드] {message}")
                    print("☁ GitHub에 올렸어요. 서버와 휴대폰에 5분 안에 자동으로 적용돼요.")
                except urllib.error.HTTPError as e:
                    if e.code == 409:
                        print("⚠ 그사이 설정이 바뀌어서 올리지 못했어요. 명령을 다시 보내 주세요.")
                    else:
                        print(f"⚠ GitHub에 올리지 못했어요: HTTP {e.code}")

            manage.save_config = save_config
            manage.push_config = push_config
            self.func(config)
        except Exception as e:
            import manage
            if isinstance(e, manage.InputCancelled):
                print("⏰ 10분 동안 답이 없어서 취소했어요." if self.timed_out
                      else "↩ 입력을 취소했어요. 아무것도 저장하지 않았습니다.")
            else:
                print(f"⚠ 오류가 발생했어요: {e}")
                save_log_error(f"[봇] {self.title} 오류: {e}")
        finally:
            self.flush()
            _SESSIONS.pop(threading.get_ident(), None)
            self.bot.session = None


##################################################
# 게이트웨이(웹소켓) — 파이썬 기본 기능만으로 만든 아주 작은 클라이언트

class WebSocket:
    def __init__(self, url, timeout=60):
        u = urllib.parse.urlparse(url)
        raw = socket.create_connection((u.hostname, u.port or 443), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: {BOT_UA}\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("웹소켓 연결이 끊김")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("웹소켓 연결 실패: " + head.split(b"\r\n")[0].decode(errors="replace"))
        self.lock = threading.Lock()

    def _exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("웹소켓 연결이 끊김")
            buf += chunk
        return buf

    def _send_frame(self, opcode, payload):
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.lock:
            self.sock.sendall(header + mask + masked)

    def send(self, obj):
        self._send_frame(0x1, json.dumps(obj).encode("utf-8"))

    def recv(self):
        """텍스트 메시지 하나를 돌려줌 (나눠서 오면 합침, ping에는 pong으로 답함)"""
        message = b""
        while True:
            b1, b2 = self._exact(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            if b2 & 0x80:
                mask = self._exact(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._exact(n)))
            else:
                payload = self._exact(n)
            if opcode == 0x8:      # 닫힘
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 0
                raise GatewayClosed(code)
            if opcode == 0x9:      # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:      # pong
                continue
            message += payload
            if fin:
                return message.decode("utf-8")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class GatewayClosed(Exception):
    def __init__(self, code):
        super().__init__(f"게이트웨이 닫힘 (코드 {code})")
        self.code = code


##################################################
# 봇 본체

class Bot:
    def __init__(self, token, github, channel_id, owner_id):
        self.token, self.github = token, github
        self.channel_id, self.owner_id = str(channel_id), str(owner_id)
        self.session = None

    # --- 보내기
    def say(self, text):
        for i in range(0, len(text), 1900):
            try:
                discord_api(f"/channels/{self.channel_id}/messages", self.token, "POST", {"content": text[i:i + 1900]})
            except Exception as e:
                save_log_error(f"[봇] 메시지 보내기 실패: {e}")

    def say_block(self, text):
        """줄 맞춤이 유지되게 코드 블록으로, 2000자 제한에 맞춰 나눠 보냄"""
        chunk = ""
        for line in text.replace("```", "'''").split("\n"):
            if len(chunk) + len(line) + 1 > 1800:
                self.say(f"```\n{chunk}\n```")
                chunk = ""
            chunk += line + "\n"
        if chunk.strip():
            self.say(f"```\n{chunk.rstrip()}\n```")

    # --- 명령 처리
    def commands(self):
        import manage
        return {
            "!목록": ("감시 목록", manage.list_targets),
            "!삭제": ("감시 삭제", manage.remove_target),
            "!cgv": ("CGV 예매 오픈 감시 추가", manage.add_cgv),
            "!메가박스": ("메가박스 예매 오픈 감시 추가", manage.add_megabox),
            "!롯데": ("롯데시네마 예매 오픈 감시 추가", manage.add_lotte),
            "!롯데시네마": ("롯데시네마 예매 오픈 감시 추가", manage.add_lotte),
            "!빈자리": ("빈자리 감시 추가", manage.add_seat_watch),
            "!쿠폰": ("쿠폰 취소분 감시 추가", manage.add_coupon_watch),
        }

    def on_message(self, d):
        if str(d.get("channel_id")) != self.channel_id:
            return
        author = d.get("author") or {}
        if author.get("bot") or str(author.get("id")) != self.owner_id:
            return
        text = (d.get("content") or "").strip()
        if not text:
            return
        cmd = text.split()[0].lower()
        if cmd in ("！", "？") or cmd.startswith("！"):   # 휴대폰 전각 느낌표도 받아 줌
            cmd = "!" + cmd[1:].replace("？", "?")
        if self.session is not None:
            if cmd in ("!취소", "취소"):
                self.session.answers.put("0")
            elif text.startswith("!"):
                self.say("⏳ 진행 중인 작업이 있어요. 묻는 말에 답하거나 `0`(또는 `!취소`)으로 취소해 주세요.")
            else:
                self.session.answers.put(text)
            return
        if cmd in HELP_COMMANDS:
            self.say(HELP)
            return
        found = self.commands().get(cmd)
        if found:
            title, func = found
            if func not in (self.commands()["!목록"][1],):
                self.say(f"🛠 **{title}** — 중간에 `0`을 보내면 취소돼요.")
            self.session = Session(self, title, func)
            self.session.start()
        elif text.startswith("!"):
            self.say("❓ 모르는 명령이에요. `!명령어`를 보내면 명령어 목록이 나와요.")

    # --- 게이트웨이 연결
    def run_once(self):
        ws = WebSocket(GATEWAY)
        stop = threading.Event()
        seq = [None]
        try:
            hello = json.loads(ws.recv())
            interval = hello["d"]["heartbeat_interval"] / 1000.0
            ws.sock.settimeout(interval * 2 + 30)   # 이 시간 동안 아무것도 안 오면 다시 연결

            def heartbeat():
                stop.wait(interval * random.random())
                while not stop.is_set():
                    try:
                        ws.send({"op": 1, "d": seq[0]})
                    except Exception:
                        return
                    stop.wait(interval)

            threading.Thread(target=heartbeat, daemon=True).start()
            ws.send({"op": 2, "d": {"token": self.token, "intents": INTENTS,
                                    "properties": {"os": "linux", "browser": "movie-open-alert",
                                                   "device": "movie-open-alert"}}})
            while True:
                msg = json.loads(ws.recv())
                if msg.get("s") is not None:
                    seq[0] = msg["s"]
                op = msg.get("op")
                if op == 0:
                    if msg.get("t") == "READY":
                        save_log_info("[봇] 디스코드에 연결됨")
                    elif msg.get("t") == "MESSAGE_CREATE":
                        try:
                            self.on_message(msg["d"])
                        except Exception as e:
                            save_log_error(f"[봇] 메시지 처리 오류: {e}")
                elif op == 1:
                    ws.send({"op": 1, "d": seq[0]})
                elif op in (7, 9):     # 다시 연결하라는 신호
                    return
        finally:
            stop.set()
            ws.close()

    def run_forever(self):
        fail = 0
        while True:
            try:
                self.run_once()
                fail = 0
                time.sleep(2)
            except GatewayClosed as e:
                if e.code == 4004:
                    send_discord("⚠️ 디스코드 봇 토큰이 맞지 않아요. 관리 프로그램의 '디스코드 봇 연결'을 다시 해 주세요.")
                    return
                if e.code == 4014:
                    send_discord("⚠️ 봇이 채팅 내용을 읽을 권한이 없어요.\n"
                                 "Discord Developer Portal → 내 봇 → Bot → 'Message Content Intent'를 켜 주세요. "
                                 "켠 뒤 휴대폰 알리미가 다시 시작되면(최대 15분) 연결돼요.")
                    return
                fail += 1
                save_log_error(f"[봇] {e}")
                time.sleep(min(10 * fail, 300))
            except Exception as e:
                fail += 1
                save_log_error(f"[봇] 연결 오류: {e}")
                time.sleep(min(10 * fail, 300))


def start_if_configured(config, role, repo, announce=False):
    """이 기기가 봇 담당이고 토큰이 있으면 봇을 켬"""
    if role != config.get("bot_device", "phone"):
        return False
    secret = load_json(SECRET_PATH, {})
    token, gh_token = secret.get("discord_bot_token"), secret.get("github_token")
    if not token or not gh_token or not repo:
        return False
    try:
        info = webhook_info()
        channel_id = info["channel_id"]
        owner_id = secret.get("discord_owner_id") or discord_api(f"/guilds/{info['guild_id']}", token)["owner_id"]
    except Exception as e:
        save_log_error(f"[봇] 시작 준비 실패: {e}")
        send_discord(f"⚠️ 디스코드 봇을 켜지 못했어요: {e}\n(봇이 알림 채널이 있는 서버에 초대됐는지 확인해 주세요)")
        return False
    builtins.print, builtins.input = _print, _input
    bot = Bot(token, GitHubConfig(repo, gh_token), channel_id, owner_id)
    threading.Thread(target=bot.run_forever, daemon=True).start()
    if announce:
        bot.say("🤖 디스코드 명령을 받을 준비가 됐어요! `!도움`을 보내 보세요.")
    return True
