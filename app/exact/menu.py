"""De tellers in het menu van Administratie: waar moet Martijn nog iets doen?"""
import datetime as dt
import traceback

from ..kern import config, db
from ..kern.web import templates
from . import betalingen, lonen, verkoop


def tellers():
    """{onderdeel: aantal}. Een fout hier mag nooit een pagina breken: dan zijn er geen tellers."""
    try:
        with db.pool.connection() as c:
            r = c.execute("""SELECT count(*) FILTER (WHERE NOT prive_betaald AND status IN ('vraag', 'klaar', 'fout', 'controle')) AS stukken,
                                    count(*) FILTER (WHERE prive_betaald AND declaratie_id IS NULL AND status IN ('vraag', 'klaar', 'fout')) AS declaraties
                             FROM adm_stukken""").fetchone()
            per = betalingen.periode(c)
            nu = dt.datetime.now(config.TZ)
            return {"stukken": r["stukken"], "declaraties": r["declaraties"], "lonen": lonen.open_aantal(c), "facturen": verkoop.open_aantal(c), "betalingen": len(betalingen.overzicht(c, per["start"])["ontbreekt"]),
                    "btw": 1 if tuple(per["volgende"]) < (nu.year, nu.month) else 0}
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return {}


templates.env.globals["adm_menu"] = tellers
