"""The Librarian bot, made the way a test needs it: active, owned by Ana, on the fake runtime."""

from backend import bot_settings as BS
from backend.store import H


def _librarian(api):
    with api.app.state.store.transaction() as c:
        if not H.bot(c, "librarian"):
            c.execute(
                "INSERT INTO bots(id,slug,display_name,effort,state,created_at) "
                "VALUES('librarian','librarian','Librarian','','active',?)",
                (H.now(),),
            )
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES('librarian',NULL,'ana')")
            BS.write(c, 'librarian', {"runtime": "fake", "host": "keeper"})
