"""Independent pinned legacy experiment; no personal data or model calls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from storage import CyreneStorage

def run(mode):
    with TemporaryDirectory(prefix="r2200-review-") as temp:
        storage = CyreneStorage(str(Path(temp) / "synth.db"))
        for owner, content in (("owner-A","claimed A"),("owner-A","other A"),("owner-B","other B")):
            storage.append_raw_log(owner,"user",content)
        a, b = storage.get_unreflected_l1("owner-A")
        c, = storage.get_unreflected_l1("owner-B")
        batch, state = storage.claim_reflection("owner-A",[a])
        if state != "claimed":
            raise AssertionError(state)
        provided_id = {"matched":a, "wrong_same_owner":b, "wrong_other_owner":c}[mode]["id"]
        try:
            accepted = storage.commit_reflection(batch,[provided_id],"owner-A")
        except RuntimeError:
            accepted = False
        reopened = CyreneStorage(str(Path(temp) / "synth.db"))
        with reopened._conn() as conn:
            marked = [r[0] for r in conn.execute("SELECT id FROM raw_logs WHERE is_reflected=1 ORDER BY id")]
            state = conn.execute("SELECT state FROM reflection_batches WHERE batch_id=?",(batch,)).fetchone()[0]
        want = {
            "matched":(True,[a["id"]],"committed"),
            "wrong_same_owner":(True,[b["id"]],"committed"),
            "wrong_other_owner":(False,[],"pending")
        }[mode]
        got = accepted,marked,state
        print(f"{mode}: claimed raw={a['id']}, presented raw={provided_id}, accepted={accepted}, marked={marked}, state={state}")
        if want != got:
            raise AssertionError((want,got))

if __name__ == "__main__":
    for mode in ("matched","wrong_other_owner","wrong_same_owner"):
        run(mode)
