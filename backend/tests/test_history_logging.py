from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.activity_logger import ActivityLogger
from app.services.history_store import HistoryCorruptionError, HistoryStore


def test_verbatim_unicode_and_incomplete_records(tmp_path):
    store = HistoryStore(tmp_path / "history.jsonl")
    text = "  فارسی\nfrançais \tEnglish\r\n"
    store.append_message("chat", "req", "user", text, message_id="user")
    store.append_message("chat", "req", "assistant", "partial", completed=False)
    assert HistoryStore(store.path).records("chat")[0]["content"] == text
    assert store.records()[1]["completed"] is False
    store.append_message("chat", "req", "user", text, message_id="user")
    assert len(store.records()) == 2


def test_unicode_line_separators_do_not_split_jsonl_records(tmp_path):
    store = HistoryStore(tmp_path / "history.jsonl")
    text = "before\u2028middle\u2029after"
    store.append_message("chat", "req", "user", text, message_id="separator")
    reopened = HistoryStore(store.path)
    assert reopened.records("chat")[0]["content"] == text
    reopened.append_message("chat", "req2", "assistant", "still works")
    assert len(reopened.records("chat")) == 2


def test_chat_page_reads_latest_records_with_cursor(tmp_path):
    store = HistoryStore(tmp_path / "history.jsonl")
    for number in range(5):
        store.append_message("chat", str(number), "user", str(number))
    page, more, cursor = store.page("chat", 2)
    assert [item["content"] for item in page] == ["3", "4"]
    assert more is True
    previous, more, cursor = store.page("chat", 2, cursor)
    assert [item["content"] for item in previous] == ["1", "2"]
    assert more is True and cursor == 2


def test_concurrent_append_order(tmp_path):
    store = HistoryStore(tmp_path / "history.jsonl")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: store.append_message("c", str(n), "user", str(n)), range(64)))
    assert [r["metadata"]["sequence"] for r in store.records()] == list(range(1, 65))


def test_partial_tail_quarantined(tmp_path):
    store = HistoryStore(tmp_path / "history.jsonl")
    store.append_message("c", "r", "user", "intact")
    with store.path.open("ab") as f:
        f.write(b'{"partial":')
    recovered = HistoryStore(store.path)
    assert len(recovered.records()) == 1
    assert next(tmp_path.glob("*.partial-*")).read_bytes() == b'{"partial":'


def test_corrupt_complete_record_not_silently_discarded(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b"broken\n")
    with pytest.raises(HistoryCorruptionError):
        HistoryStore(path)
    assert path.read_bytes() == b"broken\n"


def test_redaction_separate_from_raw(tmp_path):
    secret = "sk-" + "a" * 32
    logger = ActivityLogger(tmp_path / "system.log.jsonl")
    logger.emit(
        "provider_start",
        query=secret,
        headers={"Authorization": secret},
        nested=[{"api_key": secret}],
    )
    assert secret not in logger.store.path.read_text()
    event = logger.store.records()[0]
    assert event["timestamp"].endswith("+00:00")
    assert event["event_type"] == "provider_start"
