import hashlib
import hmac
import json
import os
import time
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
import threading

from core.config import settings
from services.encryption import decrypt, encrypt
from utils.logger import get_logger

logger = get_logger(__name__)

# Use data directory from config
MEMORY_DIR = Path(settings.data_dir)
MEMORY_DIR.mkdir(parents=True, exist_ok=True)
MEMORY_FILE = MEMORY_DIR / "history.json"
CHECKSUM_FILE = MEMORY_DIR / "history.json.sha256"
ENVELOPE_FILE = MEMORY_DIR / "history.json.enc"
SIGNATURE_FILE = MEMORY_DIR / "history.sig"
INTEGRITY_SECRET = os.getenv("MEMORY_INTEGRITY_SECRET", "change-me-securely")

# In-memory cache
_memory_cache: Dict[str, Any] = None
_cache_last_load: float = 0
_cache_ttl: float = 5.0
_cache_lock = threading.RLock()
_memory_update_lock = asyncio.Lock()  # For atomic load-modify-save cycles


def _get_envelope_path() -> Path:
    """Get encrypted envelope file path"""
    if ENVELOPE_FILE.parent == MEMORY_DIR:
        return MEMORY_FILE.with_name(f"{MEMORY_FILE.name}.enc")
    return ENVELOPE_FILE


def _get_signature_path() -> Path:
    """Get signature path next to the active memory file."""
    if SIGNATURE_FILE.parent == MEMORY_DIR:
        return MEMORY_FILE.with_name("history.sig")
    return SIGNATURE_FILE


def _is_cache_valid() -> bool:
    """Check if cache is still valid"""
    with _cache_lock:
        if _memory_cache is None:
            return False
        if time.time() - _cache_last_load < _cache_ttl:
            return True
        # Also check if file hasn't been modified externally
        try:
            if MEMORY_FILE.exists():
                mtime = MEMORY_FILE.stat().st_mtime
                return mtime <= _cache_last_load
        except Exception:
            pass
        return False


def load_memory() -> Dict[str, Any]:
    """
    Load memory data from encrypted storage with in-memory caching.
    Falls back to plaintext if encrypted file doesn't exist (migration).

    Uses 5-second cache to avoid excessive disk I/O.
    """
    global _memory_cache, _cache_last_load

    # Return cached version if still valid
    with _cache_lock:
        if _is_cache_valid():
            return _memory_cache.copy()  # Return copy to prevent mutations

    # Need to reload from disk
    data = _load_memory_from_disk()

    # Update cache
    with _cache_lock:
        _memory_cache = data.copy()
        _cache_last_load = time.time()

    return data.copy()


async def load_memory_async() -> Dict[str, Any]:
    """Async version of load_memory for use in async contexts"""
    # For now, just call sync version; could use asyncio.to_thread for true async
    return load_memory()


def _load_memory_from_disk() -> Dict[str, Any]:
    """Actual disk loading logic (sync)"""
    # Try encrypted file first
    envelope_file = _get_envelope_path()
    if envelope_file.exists():
        try:
            with open(envelope_file, "r") as f:
                envelope = json.load(f)
            decrypted = decrypt(envelope)
            return json.loads(decrypted)
        except Exception as e:
            logger.error(f"Failed to decrypt memory file: {e}")
            # Fallback to plaintext if available
            if MEMORY_FILE.exists():
                with open(MEMORY_FILE, "r") as f:
                    return json.load(f)
            raise

    # Plaintext fallback
    if MEMORY_FILE.exists():
        with open(MEMORY_FILE, "r") as f:
            return json.load(f)

    return {
        "total_scans": 0,
        "common_issues": {},
        "history": []
    }


def save_memory(data: Dict[str, Any]) -> None:
    """
    Encrypt and save memory data to disk with integrity protection.
    Uses envelope encryption with HMAC signature for tamper detection.
    
    This function is synchronous but should be called from async contexts
    via asyncio.to_thread or scheduled as a background task.
    """
    try:
        # Serialize data
        plaintext = json.dumps(data, indent=2, default=str)

        # Encrypt using envelope encryption
        envelope = encrypt(plaintext, key_id="memory")

        # Compute integrity signature
        envelope_bytes = json.dumps(envelope, separators=(",", ":")).encode()
        signature = hmac.new(
            INTEGRITY_SECRET.encode(),
            envelope_bytes,
            hashlib.sha256
        ).hexdigest()

        # Write signature file
        signature_file = _get_signature_path()
        with open(signature_file, "w") as f:
            f.write(f"{signature}\n")
            f.write(f"timestamp:{datetime.now(timezone.utc).isoformat()}\n")

        # Write encrypted envelope file atomically
        envelope_file = _get_envelope_path()
        envelope_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file = envelope_file.with_suffix(".tmp")
        with open(temp_file, "wb") as f:
            f.write(envelope_bytes)

        # Atomic replace
        temp_file.replace(envelope_file)

        # Update cache atomically
        with _cache_lock:
            global _memory_cache, _cache_last_load
            _memory_cache = data.copy()
            _cache_last_load = time.time()

        logger.debug(f"Memory saved: {len(data['history'])} history entries (signed)")

    except Exception as e:
        logger.error(f"Failed to save encrypted memory: {e}")
        raise


async def save_memory_async(data: Dict[str, Any]) -> None:
    """
    Async version of save_memory that runs the blocking write in a thread pool.
    """
    try:
        await asyncio.to_thread(save_memory, data)
    except asyncio.CancelledError:
        # Task was cancelled; log and exit silently
        logger.debug("Memory save task cancelled")
    except Exception as e:
        logger.error(f"Failed to save memory asynchronously: {e}")


def verify_memory_integrity() -> bool:
    """
    Verify integrity of memory file using signature.
    Returns True if signature is valid.
    
    Note: This forces a disk read to verify, bypassing cache.
    """
    try:
        envelope_file = _get_envelope_path()
        signature_file = _get_signature_path()
        if envelope_file.exists() and signature_file.exists():
            with open(envelope_file, "rb") as f:
                envelope_bytes = f.read()

            with open(signature_file, "r") as f:
                lines = f.readlines()
                stored_signature = lines[0].strip()

            expected = hmac.new(
                INTEGRITY_SECRET.encode(),
                envelope_bytes,
                hashlib.sha256
            ).hexdigest()

            if expected != stored_signature:
                logger.error("Memory signature verification FAILED - possible tampering")
                return False

            # Decrypt and verify structure
            envelope = json.loads(envelope_bytes)
            decrypt(envelope)

        # Check structure using latest loaded data (from cache if fresh)
        memory = load_memory()
        required_keys = {"total_scans", "common_issues", "history"}
        if not required_keys.issubset(memory.keys()):
            logger.error("Memory missing required keys")
            return False

        return (
            isinstance(memory["total_scans"], int)
            and isinstance(memory["common_issues"], dict)
            and isinstance(memory["history"], list)
        )

    except Exception as e:
        logger.error(f"Memory integrity check failed: {e}")
        return False


async def update_memory(reviewer_output: list, security_output: list, language: str, user_id: str = "anonymous") -> None:
    """
    Update memory with new analysis results atomically.
    Tracks statistics and maintains audit trail.
    
    Uses in-memory cache with asynchronous disk writes to avoid blocking.
    Protected by asyncio lock to prevent race conditions on concurrent requests.
    """
    async with _memory_update_lock:
        # Load from cache (fast, no disk I/O)
        memory = load_memory()

        memory["total_scans"] += 1

        # Track all issues (both reviewer and security findings)
        all_outputs = reviewer_output + security_output
        for item in all_outputs:
            issue = item.get("issue", "Unknown issue")
            memory["common_issues"][issue] = memory["common_issues"].get(issue, 0) + 1

        # Add to history with user tracking
        memory["history"].append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "language": language,
            "user_id": user_id,
            "review_issues": len(reviewer_output),
            "security_issues": len(security_output),
            "issue_total": len(all_outputs),
        })

        # Keep only last 500 entries
        memory["history"] = memory["history"][-500:]

        # Schedule async save (non-blocking)
        await save_memory_async(memory)


def get_insights() -> Dict[str, Any]:
    """
    Get aggregated insights from memory.
    Returns top common issues and total scan count.
    """
    memory = load_memory()

    # Sort issues by frequency
    sorted_issues = sorted(
        memory["common_issues"].items(),
        key=lambda x: x[1],
        reverse=True
    )

    return {
        "total_scans": memory["total_scans"],
        "top_issues": sorted_issues[:5],
        "recent_count": len(memory["history"])
    }


def get_user_history(user_id: str, limit: int = 50) -> list:
    """Get analysis history for a specific user"""
    memory = load_memory()
    user_entries = [
        entry for entry in memory["history"]
        if entry.get("user_id") == user_id
    ]
    return sorted(
        user_entries,
        key=lambda x: x["timestamp"],
        reverse=True
    )[:limit]


def clear_history(keep_recent: int = 0) -> int:
    """
    Clear old history entries.
    Returns number of entries removed.
    """
    memory = load_memory()
    original_count = len(memory["history"])

    if keep_recent > 0:
        memory["history"] = memory["history"][-keep_recent:]
    else:
        memory["history"] = []

    # Save immediately (not async for this operation)
    save_memory(memory)
    # Cache invalidated by save_memory
    
    removed = original_count - len(memory["history"])
    logger.info(f"Cleared {removed} history entries")
    return removed


def memory_store_writable() -> bool:
    """Check if memory storage is writable"""
    try:
        test_file = MEMORY_DIR / ".write_test"
        test_file.write_text("test")
        test_file.unlink()
        return True
    except Exception:
        return False


def backup_memory() -> Path | None:
    """Write a JSON backup of the current memory plus a SHA-256 sidecar."""
    try:
        backup_dir = MEMORY_FILE.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = backup_dir / f"history-{timestamp}.json"
        # Use latest memory (force disk read for backup consistency)
        payload = json.dumps(_load_memory_from_disk(), indent=2, default=str)
        backup_path.write_text(payload, encoding="utf-8")

        checksum = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        checksum_path = backup_path.with_suffix(".json.sha256")
        checksum_path.write_text(f"{checksum}\n", encoding="utf-8")
        return backup_path
    except Exception as e:
        logger.error(f"Memory backup failed: {e}")
        return None


def invalidate_cache() -> None:
    """Invalidate the in-memory cache (forces reload from disk on next access)"""
    global _memory_cache, _cache_last_load
    with _cache_lock:
        _memory_cache = None
        _cache_last_load = 0


# ============== Migration Utilities ==============

def migrate_to_encrypted() -> bool:
    """
    Migrate plaintext memory to encrypted storage.
    Should be run once during deployment.
    """
    envelope_file = _get_envelope_path()
    if envelope_file.exists():
        logger.info("Encrypted memory already exists")
        return False

    if not MEMORY_FILE.exists():
        logger.info("No existing memory found")
        return False

    try:
        # Load plaintext
        with open(MEMORY_FILE, "r") as f:
            data = json.load(f)

        # Encrypt and save
        save_memory(data)

        # Backup original
        backup_file = MEMORY_FILE.with_suffix(".backup")
        MEMORY_FILE.replace(backup_file)

        logger.info(f"Migration complete: {backup_file} (backup), {envelope_file} (encrypted)")
        return True

    except Exception as e:
        logger.error(f"Migration failed: {e}")
        return False
