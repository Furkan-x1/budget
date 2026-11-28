from .core import *

@app.post("/api/trades")
def create_trade(data: TradeIn):
    with db_conn() as db:
        asset_account = ensure_account(db, data.asset_account_id)
        cash_account = ensure_account(db, data.cash_account_id)
        if asset_account["id"] == cash_account["id"]:
            raise HTTPException(400, "Varlık ve ödeme hesapları farklı olmalı")
        if asset_account["asset_code"] == cash_account["asset_code"]:
            raise HTTPException(400, "İşlem için farklı türde iki hesap seçmelisin")
        if asset_account["kind"] == "credit_card" or cash_account["kind"] == "credit_card":
            raise HTTPException(400, "Varlık alım-satımında kredi kartı hesabı kullanılamaz")
        quotes = get_quote_map(db)
        if data.trade_type == "buy":
            source_id, target_id = cash_account["id"], asset_account["id"]
            source_amount, target_amount = data.cash_amount, data.asset_quantity
            category, label = "Varlık alımı", "Alım"
            cash_value_try = amount_to_try(cash_account["asset_code"], data.cash_amount, quotes)
        else:
            source_id, target_id = asset_account["id"], cash_account["id"]
            source_amount, target_amount = data.asset_quantity, data.cash_amount
            category, label = "Varlık satışı", "Satış"
            cash_value_try = amount_to_try(cash_account["asset_code"], data.cash_amount, quotes)
        entry_id = add_entry(db, entry_date=data.trade_date, entry_type="transfer",
            account_id=source_id, amount=source_amount, target_account_id=target_id,
            target_amount=target_amount, category=category,
            description=(data.description.strip() or f"{label}: {ASSETS[asset_account['asset_code']]}"),
            source_type="trade")
        db.execute(
            """INSERT INTO trade_details(entry_id,trade_type,asset_account_id,cash_account_id,asset_code,
               cash_asset_code,asset_quantity,cash_amount,cash_value_try) VALUES(?,?,?,?,?,?,?,?,?)""",
            (entry_id, data.trade_type, asset_account["id"], cash_account["id"],
             asset_account["asset_code"], cash_account["asset_code"], data.asset_quantity,
             data.cash_amount, cash_value_try))
    return {"id": entry_id, "cash_amount": data.cash_amount, "asset_quantity": data.asset_quantity}


@app.get("/api/categories")
def list_categories():
    with db_conn() as db:
        return [dict(r) for r in db.execute("SELECT * FROM categories WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall()]


@app.post("/api/categories")
def create_category(data: CategoryIn):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Kategori adı boş olamaz")
    with db_conn() as db:
        try:
            cur = db.execute("INSERT INTO categories(name,kind) VALUES(?,?)", (name, data.kind))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Bu kategori zaten mevcut")
    return {"id": cur.lastrowid}


@app.patch("/api/categories/{category_id}")
def update_category(category_id: int, data: CategoryIn):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Kategori adı boş olamaz")
    with db_conn() as db:
        row = db.execute("SELECT name FROM categories WHERE id=? AND active=1", (category_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Kategori bulunamadı")
        old_name = row["name"]
        try:
            db.execute("UPDATE categories SET name=?,kind=? WHERE id=?", (name, data.kind, category_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Bu isimde başka bir kategori zaten var")
        for table in ("entries", "schedules", "installment_plans"):
            db.execute(f"UPDATE {table} SET category=? WHERE category=?", (name, old_name))
    return {"ok": True}


@app.delete("/api/categories/{category_id}")
def delete_category(category_id: int):
    with db_conn() as db:
        row = db.execute("SELECT name FROM categories WHERE id=? AND active=1", (category_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Kategori bulunamadı")
        used = db.execute("SELECT COUNT(*) AS n FROM entries WHERE category=?", (row["name"],)).fetchone()["n"]
        used += db.execute("SELECT COUNT(*) AS n FROM schedules WHERE category=?", (row["name"],)).fetchone()["n"]
        used += db.execute("SELECT COUNT(*) AS n FROM installment_plans WHERE category=?", (row["name"],)).fetchone()["n"]
        if used:
            raise HTTPException(409, "Bu kategori geçmiş işlemlerde kullanılıyor; silmek yerine geçmişini koruyoruz.")
        db.execute("UPDATE categories SET active=0 WHERE id=?", (category_id,))
    return {"ok": True}


@app.get("/api/debts")
def list_debts():
    with db_conn() as db:
        return [dict(r) for r in db.execute("SELECT * FROM debts ORDER BY CASE WHEN outstanding=0 THEN 1 ELSE 0 END,due_date,id DESC").fetchall()]


@app.post("/api/debts")
def create_debt(data: DebtIn):
    if data.asset_code not in ASSETS:
        raise HTTPException(400, "Desteklenmeyen para/varlık türü")
    with db_conn() as db:
        opening_account = None
        if data.account_id is not None:
            opening_account = ensure_account(db, data.account_id)
            if opening_account["asset_code"] != data.asset_code:
                raise HTTPException(400, "Borçla bağlantılı hesap aynı para/varlık türünde olmalı")
            if opening_account["kind"] == "credit_card":
                raise HTTPException(400, "Borç açılışı için banka veya nakit hesabı seçmelisin")
        cur = db.execute(
            """INSERT INTO debts(name,counterparty,direction,asset_code,original_amount,outstanding,due_date,note,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (data.name.strip(), data.counterparty.strip(), data.direction, data.asset_code,
             data.amount, data.amount, data.due_date.isoformat() if data.due_date else None,
             data.note.strip(), now_iso()))
        debt_id = int(cur.lastrowid)
        if opening_account is not None:
            initial_type = "income" if data.direction == "payable" else "expense"
            initial_category = "Borç alınan para" if data.direction == "payable" else "Verilen borç"
            entry_id = add_entry(db, entry_date=date.today(), entry_type=initial_type,
                account_id=data.account_id, amount=data.amount, category=initial_category,
                description=f"{data.name.strip()} · ilk borç hareketi",
                source_type="debt_opening", source_id=debt_id)
            db.execute("INSERT INTO debt_openings(debt_id,entry_id) VALUES(?,?)", (debt_id, entry_id))
    return {"id": debt_id}


@app.post("/api/debts/{debt_id}/payment")
def pay_debt(debt_id: int, data: DebtPaymentIn):
    with db_conn() as db:
        debt = db.execute("SELECT * FROM debts WHERE id=?", (debt_id,)).fetchone()
        if debt is None:
            raise HTTPException(404, "Borç/alacak kaydı bulunamadı")
        account = ensure_account(db, data.account_id)
        if account["asset_code"] != debt["asset_code"]:
            raise HTTPException(400, f"Ödeme hesabı {debt['asset_code']} cinsinden olmalı")
        if account["kind"] == "credit_card":
            raise HTTPException(400, "Ödeme için nakit veya banka hesabı seçmelisin")
        if data.amount > float(debt["outstanding"]) + 0.000001:
            raise HTTPException(400, "Ödeme kalan borç/alacak tutarından büyük olamaz")
        entry_type = "expense" if debt["direction"] == "payable" else "income"
        category = "Borç ödemesi" if entry_type == "expense" else "Borç tahsilatı"
        entry_id = add_entry(db, entry_date=data.payment_date, entry_type=entry_type,
            account_id=data.account_id, amount=data.amount, category=category,
            description=f"{debt['name']} · ödeme/tahsilat", source_type="debt", source_id=debt_id)
        db.execute("INSERT INTO debt_payments(debt_id,entry_id,amount,created_at) VALUES(?,?,?,?)",
                   (debt_id, entry_id, data.amount, now_iso()))
        db.execute("UPDATE debts SET outstanding=MAX(0,outstanding-?) WHERE id=?", (data.amount, debt_id))
        outstanding = db.execute("SELECT outstanding FROM debts WHERE id=?", (debt_id,)).fetchone()["outstanding"]
    return {"id": entry_id, "outstanding": outstanding}


@app.delete("/api/debts/{debt_id}")
def delete_debt(debt_id: int):
    with db_conn() as db:
        if db.execute("SELECT 1 FROM debts WHERE id=?", (debt_id,)).fetchone() is None:
            raise HTTPException(404, "Borç/alacak kaydı bulunamadı")
        used = db.execute("SELECT COUNT(*) AS n FROM debt_payments WHERE debt_id=?", (debt_id,)).fetchone()["n"]
        used += db.execute("SELECT COUNT(*) AS n FROM debt_openings WHERE debt_id=?", (debt_id,)).fetchone()["n"]
        if used:
            raise HTTPException(409, "Hesap hareketi veya ödeme geçmişi bulunan borç/alacak silinemez")
        db.execute("DELETE FROM debts WHERE id=?", (debt_id,))
    return {"ok": True}


@app.get("/api/goals")
def list_goals():
    with db_conn() as db:
        rows = db.execute(
            """SELECT g.*,a.name AS account_name,a.asset_code AS account_asset_code
               FROM goals g LEFT JOIN accounts a ON a.id=g.account_id ORDER BY g.id DESC"""
        ).fetchall()
        quotes = get_quote_map(db)
        total_net_worth, rate_stale = total_net_worth_try(db, quotes)
        result = []
        for row in rows:
            item = dict(row)
            tracking_type = item.get("tracking_type") or ("account" if row["account_id"] else "unlinked")
            item["tracking_type"] = tracking_type
            if tracking_type == "total":
                item["progress"] = max(0.0, total_net_worth)
                item["account_name"] = "Toplam varlık"
                item["account_asset_code"] = "TRY"
                item["rate_stale"] = rate_stale
            elif tracking_type == "account" and row["account_id"]:
                account = ensure_account(db, row["account_id"])
                item["progress"] = max(0.0, account_balance(db, account))
                item["account_name"] = account["name"]
                item["account_asset_code"] = account["asset_code"]
                item["rate_stale"] = False
            else:
                item["progress"] = 0.0
                item["account_name"] = None
                item["account_asset_code"] = None
                item["rate_stale"] = False
            item["progress_percent"] = min(100, item["progress"] / item["target_amount"] * 100)
            item["remaining"] = max(0, item["target_amount"] - item["progress"])
            result.append(item)
    return result


@app.post("/api/goals")
def create_goal(data: GoalIn):
    if data.asset_code not in ASSETS:
        raise HTTPException(400, "Desteklenmeyen para/varlık türü")
    tracking_type = data.tracking_type or ("account" if data.account_id is not None else "unlinked")
    if tracking_type == "total":
        if data.asset_code != "TRY":
            raise HTTPException(400, "Toplam varlık hedefi TL cinsinden takip edilir")
        if data.account_id is not None:
            raise HTTPException(400, "Toplam varlık hedefinde tek hesap seçilmemeli")
    elif tracking_type == "account":
        if data.account_id is None:
            raise HTTPException(400, "Hesap takibi için bir hesap seçmelisin")
    elif data.account_id is not None:
        raise HTTPException(400, "Hesap seçmeden hedef oluştur")
    with db_conn() as db:
        if tracking_type == "account":
            account = ensure_account(db, data.account_id)
            if account["asset_code"] != data.asset_code:
                raise HTTPException(400, "Hedef hesabının para/varlık türü hedefle aynı olmalı")
        cur = db.execute(
            """INSERT INTO goals(name,target_amount,asset_code,account_id,tracking_type,target_date,note,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (data.name.strip(), data.target_amount, data.asset_code, data.account_id, tracking_type,
             data.target_date.isoformat() if data.target_date else None, data.note.strip(), now_iso()))
    return {"id": cur.lastrowid, "tracking_type": tracking_type}


@app.delete("/api/goals/{goal_id}")
def delete_goal(goal_id: int):
    with db_conn() as db:
        cur = db.execute("DELETE FROM goals WHERE id=?", (goal_id,))
        if not cur.rowcount:
            raise HTTPException(404, "Hedef bulunamadı")
    return {"ok": True}


@app.post("/api/occurrences/{source_type}/{source_id}/{occurrence_key}/uncomplete")
def uncomplete_occurrence(source_type: Literal["schedule", "installment"], source_id: int,
                          occurrence_key: str):
    with db_conn() as db:
        completed = db.execute(
            """SELECT e.* FROM completed_occurrences c JOIN entries e ON e.id=c.entry_id
               WHERE c.source_type=? AND c.source_id=? AND c.occurrence_key=?""",
            (source_type, source_id, occurrence_key),
        ).fetchone()
        if completed is None:
            raise HTTPException(404, "Gerçekleşmiş işlem kaydı bulunamadı")

        db.execute(
            """INSERT INTO occurrence_overrides(source_type,source_id,occurrence_key,due_date,amount,
               account_id,category,description,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_type,source_id,occurrence_key) DO UPDATE SET
               due_date=excluded.due_date,amount=excluded.amount,account_id=excluded.account_id,
               category=excluded.category,description=excluded.description,updated_at=excluded.updated_at""",
            (source_type, source_id, occurrence_key, completed["entry_date"], completed["amount"],
             completed["account_id"], completed["category"], completed["description"], now_iso()),
        )
        db.execute(
            """DELETE FROM completed_occurrences
               WHERE source_type=? AND source_id=? AND occurrence_key=? AND entry_id=?""",
            (source_type, source_id, occurrence_key, completed["id"]),
        )
        db.execute("DELETE FROM entries WHERE id=?", (completed["id"],))
    return {"ok": True, "status": "pending"}


@app.get("/api/month-outlook")
def month_outlook(month: str | None = None):
    selected = month or date.today().strftime("%Y-%m")
    try:
        month_start = date.fromisoformat(selected + "-01")
    except ValueError:
        raise HTTPException(400, "Ay YYYY-AA formatında olmalı")
    month_end = add_months(month_start, 1) - timedelta(days=1)
    excluded_categories = ("Borç ödemesi", "Borç tahsilatı", "Borç alınan para", "Verilen borç")
    with db_conn() as db:
        quotes = get_quote_map(db)
        rows = db.execute(
            """SELECT e.entry_type,e.entry_date,e.amount,e.category,e.description,
                      a.name AS account_name,a.asset_code
               FROM entries e JOIN accounts a ON a.id=e.account_id
               WHERE substr(e.entry_date,1,7)=? AND e.entry_type IN ('income','expense')
               AND COALESCE(e.category,'') NOT IN (?,?,?,?)
               ORDER BY e.entry_date,e.id""",
            (selected, *excluded_categories),
        ).fetchall()
        actual = {"income": 0.0, "expense": 0.0}
        actual_details = {"income": [], "expense": []}
        for row in rows:
            amount_try = amount_to_try(row["asset_code"], float(row["amount"]), quotes)
            actual[row["entry_type"]] += amount_try
            actual_details[row["entry_type"]].append({
                "description": row["description"] or "İşlem",
                "due_date": row["entry_date"],
                "category": row["category"] or "",
                "account_name": row["account_name"],
                "amount": round(float(row["amount"]), 2),
                "asset_code": row["asset_code"],
                "amount_try": round(amount_try, 2),
                "status": "completed",
            })
        planned = collect_planned(db, month_start, month_end)
        accounts = {row["id"]: row for row in db.execute("SELECT id,name,asset_code FROM accounts").fetchall()}
        expected = {"income": 0.0, "expense": 0.0}
        planned_details = {"income": [], "expense": []}
        for item in planned:
            account = accounts.get(item["account_id"])
            if account and item["entry_type"] in expected:
                amount_try = amount_to_try(account["asset_code"], float(item["amount"]), quotes)
                expected[item["entry_type"]] += amount_try
                planned_details[item["entry_type"]].append({
                    "description": item["description"],
                    "due_date": item["due_date"],
                    "category": item.get("category") or "",
                    "account_name": account["name"],
                    "amount": round(float(item["amount"]), 2),
                    "asset_code": account["asset_code"],
                    "amount_try": round(amount_try, 2),
                    "status": "pending",
                })

        # Calculate the balance sheet at the selected month end. Future-dated
        # entries after that date must not leak into an earlier month's forecast.
        current_net_worth, net_worth_rate_stale = total_net_worth_try(db, quotes, as_of=month_end)

        # For a current/future target month, carry every still-pending plan from
        # the current month's start through the selected month end. This makes
        # the total-net-worth forecast cumulative as the month picker advances.
        projection_plans = []
        if month_end >= date.today():
            projection_start = date.today().replace(day=1)
            projection_plans = collect_planned(db, projection_start, month_end)
        projection_expected = {"income": 0.0, "expense": 0.0}
        for item in projection_plans:
            account = accounts.get(item["account_id"])
            if account and item["entry_type"] in projection_expected:
                amount_try = amount_to_try(account["asset_code"], float(item["amount"]), quotes)
                projection_expected[item["entry_type"]] += amount_try
    income = actual["income"] + expected["income"]
    expense = actual["expense"] + expected["expense"]
    projected_total_net_worth = (
        current_net_worth + projection_expected["income"] - projection_expected["expense"]
    )
    return {
        "month": selected,
        "current_total_net_worth": round(current_net_worth, 2),
        "projected_total_net_worth": round(projected_total_net_worth, 2),
        "actual_income": round(actual["income"], 2),
        "actual_expense": round(actual["expense"], 2),
        "planned_income": round(expected["income"], 2),
        "planned_expense": round(expected["expense"], 2),
        "total_income": round(income, 2),
        "total_expense": round(expense, 2),
        "projected_net": round(income - expense, 2),
        "planned_count": len(planned),
        "projected_plan_count": len(projection_plans),
        "income_item_count": len(actual_details["income"]) + len(planned_details["income"]),
        "expense_item_count": len(actual_details["expense"]) + len(planned_details["expense"]),
        "planned_income_items": actual_details["income"] + planned_details["income"],
        "planned_expense_items": actual_details["expense"] + planned_details["expense"],
        "quote_stale": net_worth_rate_stale or any(q["is_stale"] for code, q in quotes.items() if code != "TRY"),
    }


@app.get("/api/analytics")
def analytics(month: str | None = None, months: int = 12):
    selected = month or date.today().strftime("%Y-%m")
    try:
        selected_date = date.fromisoformat(selected + "-01")
    except ValueError:
        raise HTTPException(400, "Ay YYYY-AA formatında olmalı")
    months = min(max(months, 3), 36)
    previous_date = add_months(selected_date, -1)
    previous_month = previous_date.strftime("%Y-%m")
    month_end = add_months(selected_date, 1) - timedelta(days=1)
    days_in_month = calendar.monthrange(selected_date.year, selected_date.month)[1]

    excluded_categories = ("Borç ödemesi", "Borç tahsilatı", "Borç alınan para", "Verilen borç")
    with db_conn() as db:
        quotes = get_quote_map(db)
        monthly = []
        for offset in range(months - 1, -1, -1):
            start = add_months(selected_date, -offset)
            key = start.strftime("%Y-%m")
            rows = db.execute(
                """SELECT e.entry_type,e.amount,a.asset_code FROM entries e
                   JOIN accounts a ON a.id=e.account_id
                   WHERE substr(e.entry_date,1,7)=? AND e.entry_type IN ('income','expense')
                   AND COALESCE(e.category,'') NOT IN (?,?,?,?)""",
                (key, *excluded_categories)).fetchall()
            income = sum(amount_to_try(r["asset_code"], float(r["amount"]), quotes)
                         for r in rows if r["entry_type"] == "income")
            expense = sum(amount_to_try(r["asset_code"], float(r["amount"]), quotes)
                          for r in rows if r["entry_type"] == "expense")
            monthly.append({
                "month": key, "income": round(income, 2), "expense": round(expense, 2),
                "net": round(income-expense, 2),
            })

        daily_rows = db.execute(
            """SELECT e.entry_date,e.entry_type,e.amount,a.asset_code FROM entries e
               JOIN accounts a ON a.id=e.account_id
               WHERE substr(e.entry_date,1,7)=? AND e.entry_type IN ('income','expense')
               AND COALESCE(e.category,'') NOT IN (?,?,?,?)""",
            (selected, *excluded_categories)).fetchall()
        daily_map: dict[str, dict[str, float]] = {}
        for row in daily_rows:
            day = row["entry_date"]
            daily_map.setdefault(day, {"income": 0.0, "expense": 0.0})
            daily_map[day][row["entry_type"]] += amount_to_try(row["asset_code"], float(row["amount"]), quotes)
        daily = []
        cumulative_expense = 0.0
        for day_no in range(1, days_in_month + 1):
            day = date(selected_date.year, selected_date.month, day_no).isoformat()
            amounts = daily_map.get(day, {"income": 0.0, "expense": 0.0})
            cumulative_expense += amounts["expense"]
            daily.append({
                "date": day, "day": day_no,
                "income": round(amounts["income"], 2), "expense": round(amounts["expense"], 2),
                "net": round(amounts["income"]-amounts["expense"], 2),
                "cumulative_expense": round(cumulative_expense, 2),
            })

        def category_totals_for(month_key: str) -> dict[str, float]:
            rows = db.execute(
                """SELECT e.category,e.amount,a.asset_code FROM entries e
                   JOIN accounts a ON a.id=e.account_id
                   WHERE substr(e.entry_date,1,7)=? AND e.entry_type='expense'
                   AND COALESCE(e.category,'') NOT IN (?,?,?,?)""",
                (month_key, *excluded_categories)).fetchall()
            totals: dict[str, float] = {}
            for row in rows:
                name = row["category"] or "Kategorisiz"
                totals[name] = totals.get(name, 0.0) + amount_to_try(row["asset_code"], float(row["amount"]), quotes)
            return totals

        current_categories = category_totals_for(selected)
        previous_categories = category_totals_for(previous_month)
        categories = [
            {"name": name, "amount": round(amount, 2),
             "previous_amount": round(previous_categories.get(name, 0.0), 2),
             "change": round((amount/previous_categories[name]-1)*100, 1) if previous_categories.get(name, 0)>0 else None}
            for name, amount in sorted(current_categories.items(), key=lambda x: -x[1])
        ]
        snapshots = [dict(r) for r in db.execute(
            "SELECT * FROM net_worth_snapshots ORDER BY snapshot_date DESC LIMIT 365").fetchall()][::-1]

    current_month = monthly[-1]
    prior_month = monthly[-2] if len(monthly) > 1 else {"income": 0.0, "expense": 0.0, "net": 0.0}
    income = current_month["income"]
    expense = current_month["expense"]
    net = current_month["net"]
    elapsed_days = date.today().day if selected == date.today().strftime("%Y-%m") else days_in_month
    average_daily_expense = expense / max(1, min(days_in_month, elapsed_days))
    savings_rate = (net / income * 100) if income > 0 else None

    return {
        "month": selected, "previous_month": previous_month,
        "monthly": monthly, "daily": daily, "categories": categories,
        "summary": {
            "income": income, "expense": expense, "net": net,
            "savings_rate": round(savings_rate, 1) if savings_rate is not None else None,
            "average_daily_expense": round(average_daily_expense, 2),
            "income_previous": prior_month["income"], "expense_previous": prior_month["expense"],
            "net_previous": prior_month["net"],
            "income_change": round((income/prior_month["income"]-1)*100,1) if prior_month["income"] else None,
            "expense_change": round((expense/prior_month["expense"]-1)*100,1) if prior_month["expense"] else None,
            "net_change": round((net-prior_month["net"]),2),
            "top_category": categories[0] if categories else None,
        },
        "net_worth_history": snapshots,
        "note": "Geçmiş dövizli işlemlerin TL karşılığı mevcut kurlarla hesaplanır; net varlık grafiği ise kaydedildiği günün değerini korur.",
    }


@app.get("/api/backup")
def backup():
    if not DB_PATH.exists():
        raise HTTPException(404, "Henüz veritabanı bulunamadı")
    return FileResponse(DB_PATH, media_type="application/octet-stream", filename="budget-backup.db")


class EntryUpdate(BaseModel):
    entry_date: date | None = None
    amount: float | None = Field(default=None, gt=0)
    target_amount: float | None = Field(default=None, gt=0)
    category: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=160)
    trade_asset_quantity: float | None = Field(default=None, gt=0)
    trade_cash_amount: float | None = Field(default=None, gt=0)


class OccurrenceUpdate(BaseModel):
    due_date: date | None = None
    amount: float | None = Field(default=None, gt=0)
    account_id: int | None = None
    category: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=160)


def update_entry_record(db: sqlite3.Connection, entry: sqlite3.Row, fields: dict) -> None:
    updates: dict = {}
    for key in ("entry_date", "category", "description"):
        if key in fields and fields[key] is not None:
            value = fields[key].isoformat() if key == "entry_date" else fields[key].strip()
            updates[key] = value

    trade = db.execute("SELECT * FROM trade_details WHERE entry_id=?", (entry["id"],)).fetchone()
    if trade:
        quantity = float(fields.get("trade_asset_quantity", trade["asset_quantity"]))
        cash_amount = float(fields.get("trade_cash_amount", trade["cash_amount"]))
        if "amount" in fields or "target_amount" in fields:
            raise HTTPException(400, "Alım/satım için varlık miktarı ve gerçek nakit tutarı ayrı düzenlenmeli")
        if quantity <= 0 or cash_amount <= 0:
            raise HTTPException(400, "Alım/satım tutarları sıfırdan büyük olmalı")
        if trade["trade_type"] == "buy":
            updates["amount"] = cash_amount
            updates["target_amount"] = quantity
        else:
            updates["amount"] = quantity
            updates["target_amount"] = cash_amount
        quotes = get_quote_map(db)
        cash_quote = quotes.get(trade["cash_asset_code"])
        cash_value_try = cash_amount if trade["cash_asset_code"] == "TRY" else (
            cash_amount * float(cash_quote["bid"]) if cash_quote else 0.0
        )
        db.execute(
            """UPDATE trade_details SET asset_quantity=?,cash_amount=?,cash_value_try=?
               WHERE entry_id=?""", (quantity, cash_amount, cash_value_try, entry["id"])
        )
    elif entry["source_type"] in ("debt", "debt_opening") and "amount" in fields:
        new_amount = float(fields["amount"])
        if entry["source_type"] == "debt":
            payment = db.execute("SELECT debt_id FROM debt_payments WHERE entry_id=?", (entry["id"],)).fetchone()
            if payment:
                debt = db.execute("SELECT * FROM debts WHERE id=?", (payment["debt_id"],)).fetchone()
                paid_other = db.execute(
                    "SELECT COALESCE(SUM(amount),0) AS total FROM debt_payments WHERE debt_id=? AND entry_id!=?",
                    (payment["debt_id"], entry["id"]),
                ).fetchone()["total"]
                if new_amount + float(paid_other) > float(debt["original_amount"]) + 0.000001:
                    raise HTTPException(400, "Düzenlenen ödemelerin toplamı borcun ilk tutarını aşamaz")
                db.execute("UPDATE debt_payments SET amount=? WHERE entry_id=?", (new_amount, entry["id"]))
                db.execute("UPDATE debts SET outstanding=MAX(0,original_amount-(SELECT COALESCE(SUM(amount),0) FROM debt_payments WHERE debt_id=?)) WHERE id=?",
                           (payment["debt_id"], payment["debt_id"]))
        else:
            opening = db.execute("SELECT debt_id FROM debt_openings WHERE entry_id=?", (entry["id"],)).fetchone()
            if opening:
                paid = db.execute("SELECT COALESCE(SUM(amount),0) AS total FROM debt_payments WHERE debt_id=?",
                                  (opening["debt_id"],)).fetchone()["total"]
                if new_amount + 0.000001 < float(paid):
                    raise HTTPException(400, "İlk borç tutarı, daha önce yapılan ödemelerin toplamından küçük olamaz")
                db.execute("UPDATE debts SET original_amount=?,outstanding=? WHERE id=?",
                           (new_amount, new_amount-float(paid), opening["debt_id"]))
        updates["amount"] = new_amount
    elif "amount" in fields:
        updates["amount"] = float(fields["amount"])

    if "target_amount" in fields and not trade:
        if entry["entry_type"] != "transfer":
            raise HTTPException(400, "Hedef tutar yalnızca transferlerde düzenlenebilir")
        updates["target_amount"] = float(fields["target_amount"])

    if updates:
        assignments = ", ".join(f"{key}=?" for key in updates)
        db.execute(f"UPDATE entries SET {assignments} WHERE id=?", (*updates.values(), entry["id"]))


@app.patch("/api/entries/{entry_id}")
def update_entry(entry_id: int, data: EntryUpdate):
    fields = data.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(400, "Düzenlenecek alan gönderilmedi")
    with db_conn() as db:
        entry = db.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        if entry is None:
            raise HTTPException(404, "İşlem bulunamadı")
        update_entry_record(db, entry, fields)
        updated = db.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
    return {"ok": True, "entry": dict(updated)}


@app.get("/api/occurrences")
def list_occurrences(from_date: date | None = None, to_date: date | None = None):
    today = date.today()
    start = from_date or add_months(today.replace(day=1), -6)
    end = to_date or (add_months(today.replace(day=1), 12) - timedelta(days=1))
    if end < start:
        raise HTTPException(400, "Bitiş tarihi başlangıçtan önce olamaz")
    if (end - start).days > 1100:
        raise HTTPException(400, "Tek istekte en fazla yaklaşık 3 yıllık dönem listelenebilir")
    with db_conn() as db:
        items = collect_occurrences(db, start, end)
    return items


@app.patch("/api/occurrences/{source_type}/{source_id}/{occurrence_key}")
def update_occurrence(source_type: Literal["schedule", "installment"], source_id: int,
                      occurrence_key: str, data: OccurrenceUpdate):
    fields = data.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(400, "Düzenlenecek alan gönderilmedi")
    with db_conn() as db:
        completed = db.execute(
            """SELECT e.* FROM completed_occurrences c JOIN entries e ON e.id=c.entry_id
               WHERE c.source_type=? AND c.source_id=? AND c.occurrence_key=?""",
            (source_type, source_id, occurrence_key),
        ).fetchone()
        if completed:
            patch = {
                "entry_date": fields.get("due_date"),
                "amount": fields.get("amount"),
                "category": fields.get("category"),
                "description": fields.get("description"),
            }
            patch = {k: v for k, v in patch.items() if v is not None}
            update_entry_record(db, completed, patch)
            return {"ok": True, "status": "completed", "entry_id": completed["id"]}

        if source_type == "schedule":
            schedule = db.execute("SELECT * FROM schedules WHERE id=?", (source_id,)).fetchone()
            if schedule is None:
                raise HTTPException(404, "Tekrarlanan işlem bulunamadı")
            try:
                canonical_date = date.fromisoformat(occurrence_key)
            except ValueError:
                raise HTTPException(400, "Tekrarlanan işlem anahtarı geçersiz")
            if canonical_date not in schedule_dates(schedule, canonical_date, canonical_date):
                raise HTTPException(404, "Bu tarih tekrarlanan işlem takviminde bulunamadı")
            base_account_id = schedule["account_id"]
        else:
            plan = db.execute("SELECT * FROM installment_plans WHERE id=?", (source_id,)).fetchone()
            if plan is None:
                raise HTTPException(404, "Taksit planı bulunamadı")
            try:
                no = int(occurrence_key)
            except ValueError:
                raise HTTPException(400, "Taksit numarası geçersiz")
            if no < 1 or no > int(plan["total_installments"]):
                raise HTTPException(404, "Bu taksit plan içinde bulunamadı")
            base_account_id = plan["account_id"]

        if "account_id" in fields and fields["account_id"] is not None:
            ensure_account(db, fields["account_id"])
        old = occurrence_override(db, source_type, source_id, occurrence_key)
        values = {
            "due_date": fields.get("due_date", old.get("due_date")),
            "amount": fields.get("amount", old.get("amount")),
            "account_id": fields.get("account_id", old.get("account_id") or base_account_id),
            "category": fields.get("category", old.get("category")),
            "description": fields.get("description", old.get("description")),
        }
        db.execute(
            """INSERT INTO occurrence_overrides(source_type,source_id,occurrence_key,due_date,amount,
               account_id,category,description,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_type,source_id,occurrence_key) DO UPDATE SET
               due_date=excluded.due_date,amount=excluded.amount,account_id=excluded.account_id,
               category=excluded.category,description=excluded.description,updated_at=excluded.updated_at""",
            (source_type, source_id, occurrence_key,
             values["due_date"].isoformat() if isinstance(values["due_date"], date) else values["due_date"],
             values["amount"], values["account_id"], values["category"], values["description"], now_iso()),
        )
    return {"ok": True, "status": "pending"}
