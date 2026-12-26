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


def test_lead_character_refs_sql_handles_zero_one_and_multiple_characters():
    conn = sqlite3.connect(":memory:")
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
    # 0 characters
    assert _load_lead_character_refs_sqlite(conn, project_id="p_empty", narrative_goal="nobody", act_number=1) == (None, None)

    # 1 character with state
    conn.execute(
        "INSERT INTO characters VALUES ('c1', 'p1', 'Raka', 'detective', 'http://x/raka_face.png', 'http://x/raka_front.png', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO character_states VALUES (1, 'c1', 's1', '#State 01', 'coat', 'none', 'focused')"
    )
    assert _load_lead_character_refs_sqlite(conn, project_id="p1", narrative_goal="Raka investigates", act_number=1) == (
        "http://x/raka_face.png",
        "http://x/raka_front.png",
    )

    # Multiple characters (select matching character by narrative_goal)
    conn.execute(
        "INSERT INTO characters VALUES ('c2', 'p1', 'Sinta', 'scientist', 'http://x/sinta_face.png', 'http://x/sinta_front.png', '2026-01-02')"
    )
    conn.execute(
        "INSERT INTO character_states VALUES (2, 'c2', 's2', '#State 01', 'lab coat', 'none', 'calm')"
    )
    assert _load_lead_character_refs_sqlite(conn, project_id="p1", narrative_goal="Sinta enters the lab", act_number=1) == (
        "http://x/sinta_face.png",
        "http://x/sinta_front.png",
    )

    # Parameterized binding safely handles SQL metacharacters
    assert _load_lead_character_refs_sqlite(conn, project_id="p1' OR '1'='1", narrative_goal="Raka", act_number=1) == (None, None)
    conn.close()


def test_lead_character_refs_sql_without_optional_id_and_scene_id_columns():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE characters ("
        "id TEXT PRIMARY KEY, project_id TEXT, name TEXT, base_prompt TEXT, "
        "closeup_image_url TEXT, front_image_url TEXT, created_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE character_states ("
        "character_id TEXT, state_code TEXT, "
        "wardrobe TEXT, injuries_and_wear TEXT, expression_anchor TEXT)"
    )
    conn.execute(
        "INSERT INTO characters VALUES ('c1', 'p1', 'Hero', 'base', 'http://x/face.png', 'http://x/front.png', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO character_states VALUES ('c1', '#State 01', 'jacket', 'none', 'steady')"
    )
    assert _load_lead_character_refs_sqlite(conn, project_id="p1", narrative_goal="Hero walks", act_number=1) == (
        "http://x/face.png",
        "http://x/front.png",
    )
    conn.close()
