import sqlite3

from backend.app.services.scene_batch_orchestrator import _load_lead_character_refs_sqlite


def _setup_db(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE characters ("
        "id TEXT PRIMARY KEY, project_id TEXT, name TEXT, base_prompt TEXT, "
        "closeup_image_url TEXT, front_image_url TEXT, created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE character_states ("
        "id INTEGER PRIMARY KEY, character_id TEXT, scene_id TEXT, state_code TEXT, "
        "wardrobe TEXT, injuries_and_wear TEXT, expression_anchor TEXT)"
    )
    conn.execute(
        "INSERT INTO characters (id, project_id, name, base_prompt, closeup_image_url, front_image_url, created_at) "
        "VALUES ('c1', 'p1', 'Hero', 'base prompt', "
        "'http://x/closeup.png', 'http://x/front.png', '2026-01-01 00:00:00')"
    )
    conn.commit()


def test_lead_character_refs_sql_is_valid_when_character_states_has_id_column():
    """Regression: the character_states SELECT must be parseable by SQLite.

    The query is built as f"SELECT{_id_col}, character_id... FROM character_states
    WHERE character_id IN (...). A wrong prefix (e.g. ", id") yields
    "SELECT, id, ..." -> OperationalError: near ",": syntax error.
    """
    conn = sqlite3.connect(":memory:")
    _setup_db(conn)
    refs = _load_lead_character_refs_sqlite(conn, project_id="p1", narrative_goal="hero", act_number=1)
    assert refs == ("http://x/closeup.png", "http://x/front.png")
    conn.close()
