"""Additional MIG REST quota scoped to one principal and UTC month."""


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mig_monthly_quota_bonus (
        principal TEXT NOT NULL,
        month TEXT NOT NULL,
        calls INTEGER NOT NULL CHECK (typeof(calls) = 'integer' AND calls > 0),
        PRIMARY KEY (principal, month)
    )""")


def effective_limit(db, principal, month, plan_limit):
    bonus = db.execute(
        "SELECT calls FROM mig_monthly_quota_bonus WHERE principal=? AND month=?",
        (principal, month),
    ).fetchone()
    return plan_limit + (bonus[0] if bonus else 0)
