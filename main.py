import asyncio
import random
from pathlib import Path
import discord

TOKENS_FILE = Path(__file__).resolve().parent / "tokens.txt"
TARGET_GUILD_ID = 1075480726151110656
KHOOBSURAT_USER_ID = {
    1481751768449814579,
    1552925038653472843,
    1544911663256440903,
}
MAX_RUNTIME_SECONDS = 5 * 3600 + 50 * 60

online_workers: set[int] = set()
# Maps (message_id, emoji_key) -> {worker_index: delay_slot}
reaction_assignments: dict[tuple[int, str], dict[int, int]] = {}
seen_reactions: set[tuple[int, int, str]] = set()


def log(msg: str):
    print(msg, flush=True)


def emoji_dedup_key(payload_emoji) -> str:
    eid = getattr(payload_emoji, "id", None)
    if eid is not None:
        return f"id:{eid}"
    ename = getattr(payload_emoji, "name", None) or str(payload_emoji)
    return f"name:{ename}"


def build_emoji_to_add(payload_emoji):
    eid = getattr(payload_emoji, "id", None)
    ename = getattr(payload_emoji, "name", None)
    animated = bool(getattr(payload_emoji, "animated", False))
    if eid is not None:
        return discord.PartialEmoji(name=ename or "_", id=int(eid), animated=animated)
    return ename or str(payload_emoji)


def load_tokens_from_file(path: Path) -> list[tuple[int, int, str]]:
    if not path.exists():
        raise FileNotFoundError(f"Tokens file not found: {path}")

    entries: list[tuple[int, str]] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            tok = stripped.strip('"').strip("'")
            if tok:
                entries.append((line_no, tok))

    if not entries:
        raise ValueError(f"No tokens found in {path}")

    seen: set[str] = set()
    result: list[tuple[int, int, str]] = []
    w_idx = 1
    for line_no, tok in entries:
        if tok in seen:
            log(f"[!] Line {line_no} token is a duplicate — skipping.")
            continue
        seen.add(tok)
        result.append((line_no, w_idx, tok))
        w_idx += 1
    return result


class KhoobsuratMirrorClient(discord.Client):
    def __init__(self, token: str, worker_index: int, line_number: int, **kwargs):
        super().__init__(**kwargs)
        self.token = token
        self.worker_index = worker_index
        self.line_number = line_number
        self.role = f"WORKER-{worker_index}"

    async def on_ready(self):
        if self.user and self.user.id not in KHOOBSURAT_USER_ID:
            online_workers.add(self.worker_index)
        log(f"[+] [{self.role}] (Line {self.line_number}) Online as {self.user} ({self.user.id})")

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id != TARGET_GUILD_ID:
            return
        if payload.user_id not in KHOOBSURAT_USER_ID:
            return
        if self.user and self.user.id in KHOOBSURAT_USER_ID:
            return

        ekey = emoji_dedup_key(payload.emoji)
        event_key = (payload.message_id, ekey)

        # First worker to see this reaction picks a random half-to-full subset of online workers
        if event_key not in reaction_assignments:
            pool = list(online_workers) or [self.worker_index]
            total = len(pool)
            min_count = max(1, total // 2)
            chosen_count = random.randint(min_count, total)
            chosen_workers = random.sample(pool, chosen_count)
            random.shuffle(chosen_workers)
            reaction_assignments[event_key] = {w_idx: slot for slot, w_idx in enumerate(chosen_workers)}
            log(f"[*] Selected {chosen_count}/{total} workers for msg {payload.message_id} ({ekey})")

            if len(reaction_assignments) > 5000:
                oldest = next(iter(reaction_assignments))
                reaction_assignments.pop(oldest, None)

        assigned_slots = reaction_assignments[event_key]
        if self.worker_index not in assigned_slots:
            return

        dedup_key = (self.worker_index, payload.message_id, ekey)
        if dedup_key in seen_reactions:
            return
        seen_reactions.add(dedup_key)
        if len(seen_reactions) > 10000:
            oldest = next(iter(seen_reactions))
            seen_reactions.discard(oldest)

        emoji_to_add = build_emoji_to_add(payload.emoji)
        slot = assigned_slots[self.worker_index]
        try:
            channel = self.get_channel(payload.channel_id) or await self.fetch_channel(payload.channel_id)
            partial_msg = channel.get_partial_message(payload.message_id)
            delay = random.uniform(0.25, 0.7) + (slot * random.uniform(0.25, 0.45))
            await asyncio.sleep(delay)
            await partial_msg.add_reaction(emoji_to_add)
            log(f"[+] [{self.role}] Mirrored {emoji_to_add} on msg {payload.message_id}")
        except discord.Forbidden:
            log(f"[!] [{self.role}] Forbidden on channel {payload.channel_id}")
        except discord.HTTPException as exc:
            log(f"[!] [{self.role}] HTTP {exc.status}: {exc.text}")
        except Exception as exc:
            log(f"[!] [{self.role}] Error: {exc}")


async def shutdown_clients(clients: list[KhoobsuratMirrorClient]):
    await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)


async def run_client(client: KhoobsuratMirrorClient):
    try:
        await client.start(client.token)
    except discord.ConnectionClosed as exc:
        online_workers.discard(client.worker_index)
        if exc.code == 4004:
            log(f"[!] Line {client.line_number} ({client.role}) token is expired or invalid (4004).")
        else:
            log(f"[!] Line {client.line_number} ({client.role}) WebSocket closed ({exc.code}): {exc.reason}")
    except discord.LoginFailure as exc:
        online_workers.discard(client.worker_index)
        log(f"[!] Line {client.line_number} ({client.role}) token is expired or invalid: {exc}")
    except Exception as exc:
        online_workers.discard(client.worker_index)
        log(f"[!] Line {client.line_number} ({client.role}) unexpected error: {exc}")


async def main():
    token_entries = load_tokens_from_file(TOKENS_FILE)
    clients = [
        KhoobsuratMirrorClient(token=tok, worker_index=w_idx, line_number=line_no)
        for line_no, w_idx, tok in token_entries
    ]

    tasks = [asyncio.create_task(run_client(client)) for client in clients]

    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=MAX_RUNTIME_SECONDS,
        )
    except asyncio.TimeoutError:
        log("[*] Reached 5h50m session window — shutting down cleanly for next scheduled run.")
        await shutdown_clients(clients)


if __name__ == "__main__":
    asyncio.run(main())
