import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for
from core.database import database_connection
from core.audit import record_changes
from core.auth import current_user_access
from communication_setting.serial_monitor import monitor

main_bp = Blueprint("main_screen", __name__)

@main_bp.get("/")
def index():
    user, permissions = current_user_access()
    if user and user.get("role") != "admin":
        default_screen = user.get("default_screen") or ("allocation" if "allocation" in permissions and "main" not in permissions else "main")
        if default_screen == "allocation" and "allocation" in permissions and "main" not in permissions:
            return redirect(url_for("main_screen.material_allocation_page"))
    return render_template("main.html")

@main_bp.get("/settings")
def settings_page(): return render_template("settings.html")

@main_bp.get("/melt-settings")
def melt_settings_page(): return render_template("melt_number_settings.html")

@main_bp.get("/material-allocation")
def material_allocation_page(): return render_template("material_allocation.html")

@main_bp.get("/contact-us")
@main_bp.get("/contactus")
@main_bp.get("/contact")
def contact_us_page(): return render_template("contact_us.html")

@main_bp.get("/api/furnaces")
def furnaces():
    with database_connection() as connection:
        rows=connection.execute("SELECT id,image_name AS name,image_url FROM product_images WHERE image_type='furnace' ORDER BY id").fetchall()
    return jsonify([dict(row) for row in rows])


def next_melt_serial(connection, furnace_id, start_serial):
    used = connection.execute(
        "SELECT COALESCE(MAX(melt_serial),0) FROM weight_captures WHERE furnace_id=?",
        (str(furnace_id),),
    ).fetchone()[0]
    finalized = connection.execute(
        "SELECT COALESCE(MAX(melt_serial),0) FROM melt_material_allocations WHERE furnace_id=? AND completed_at IS NOT NULL",
        (furnace_id,),
    ).fetchone()[0]
    used = max(int(used), int(finalized))
    return max(start_serial, int(used) + 1), int(used)

def numeric_weight(value):
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(match.group()) if match else 0.0


def weight_amount(value):
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return Decimal(match.group()) if match else None


def threshold_setting(value, label):
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if not re.fullmatch(r"\d+(?:\.\d{1,3})?", text):
        raise ValueError(f"{label} must be a positive kg value with up to 3 decimal places")
    try:
        amount = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"Enter a valid {label.lower()}") from error
    if not 0 < amount <= Decimal("999999999.999"):
        raise ValueError(f"{label} must be greater than 0 and at most 999999999.999 kg")
    return format(amount, "f")


def threshold_percent_setting(value):
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        raise ValueError("Excessive threshold percentage must be a number between 0 and 100 with up to 2 decimal places")
    try:
        amount = Decimal(text)
    except InvalidOperation as error:
        raise ValueError("Enter a valid threshold percentage") from error
    if not Decimal(0) <= amount <= Decimal("100"):
        raise ValueError("Excessive threshold percentage must be between 0 and 100%")
    return f"{amount:f}".rstrip('0').rstrip('.') if '.' in f"{amount:f}" else str(amount)

def furnace_prefix(name):
    value = str(name or "").strip()
    trailing = re.search(r"([A-Za-z])\s*$", value)
    if trailing:
        return trailing.group(1).upper()
    first = re.search(r"[A-Za-z0-9]", value)
    return first.group(0).upper() if first else "M"


@main_bp.get("/api/melt-number-settings")
def melt_number_settings():
    with database_connection() as connection:
        furnaces = connection.execute(
            "SELECT id,image_name,melt_start_serial FROM product_images WHERE image_type='furnace' ORDER BY id"
        ).fetchall()
        items = []
        for furnace in furnaces:
            next_serial, _ = next_melt_serial(connection, furnace["id"], furnace["melt_start_serial"])
            items.append({
                "furnace_id": furnace["id"],
                "furnace_name": furnace["image_name"],
                "start_serial": furnace["melt_start_serial"],
                "next_serial": next_serial,
                "next_melt_number": f'{furnace_prefix(furnace["image_name"])}{next_serial}',
            })
    return jsonify(items)


@main_bp.route("/api/melt-threshold-settings", methods=["GET", "PUT"])
def melt_threshold_settings():
    with database_connection() as connection:
        row = connection.execute(
            "SELECT individual_threshold_kg, melt_threshold_kg, threshold_percent FROM melt_threshold_settings WHERE id=1"
        ).fetchone()
    if request.method == "GET":
        if not row:
            return jsonify({"individual_threshold_kg": None, "melt_threshold_kg": None})
        data = dict(row)
        if "threshold_percent" in data and data["threshold_percent"] is None:
            del data["threshold_percent"]
        return jsonify(data)

    payload = request.get_json(silent=True) or {}
    try:
        individual_threshold = threshold_setting(payload.get("individual_threshold_kg"), "Individual threshold")
        melt_threshold = threshold_setting(payload.get("melt_threshold_kg"), "Total melt threshold")
        threshold_percent = threshold_percent_setting(payload.get("threshold_percent")) if "threshold_percent" in payload else (row["threshold_percent"] if row and "threshold_percent" in row.keys() else None)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with database_connection() as connection:
        connection.execute("""
            INSERT INTO melt_threshold_settings (
                id, individual_threshold_kg, melt_threshold_kg, threshold_percent, updated_at
            ) VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                individual_threshold_kg=excluded.individual_threshold_kg,
                melt_threshold_kg=excluded.melt_threshold_kg,
                threshold_percent=excluded.threshold_percent,
                updated_at=excluded.updated_at
        """, (individual_threshold, melt_threshold, threshold_percent, updated_at))
    before = dict(row) if row else {}
    after = {"individual_threshold_kg": individual_threshold, "melt_threshold_kg": melt_threshold}
    if "threshold_percent" in payload or (row and row["threshold_percent"] is not None):
        after["threshold_percent"] = threshold_percent
    record_changes("melt_threshold_settings", 1, "update", before, after)
    return jsonify({"ok": True, **after})


@main_bp.route("/api/capture-display-settings", methods=["GET", "PUT"])
def capture_display_settings():
    with database_connection() as connection:
        row = connection.execute(
            "SELECT success_display_seconds FROM capture_display_settings WHERE id=1"
        ).fetchone()
    if request.method == "GET":
        return jsonify({"success_display_seconds": row["success_display_seconds"] if row else 10})

    value = (request.get_json(silent=True) or {}).get("success_display_seconds")
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value or "")) or not 1 <= int(value) <= 300:
        return jsonify({"error": "Enter a duration between 1 and 300 seconds"}), 400
    seconds = int(value)
    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with database_connection() as connection:
        connection.execute("""
            INSERT INTO capture_display_settings (id, success_display_seconds, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                success_display_seconds=excluded.success_display_seconds,
                updated_at=excluded.updated_at
        """, (seconds, updated_at))
    record_changes("capture_display_settings", 1, "update",
                   {"success_display_seconds": row["success_display_seconds"] if row else 10},
                   {"success_display_seconds": seconds})
    return jsonify({"ok": True, "success_display_seconds": seconds})


@main_bp.put("/api/melt-number-settings/<int:furnace_id>")
def update_melt_number_setting(furnace_id):
    payload = request.get_json(silent=True) or {}
    value = payload.get("start_serial")
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value or "")):
        return jsonify({"ok": False, "error": "Enter a positive starting serial number"}), 400
    start_serial = int(value)
    if start_serial > 999999999:
        return jsonify({"ok": False, "error": "Starting serial must be 999999999 or less"}), 400
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        furnace = connection.execute(
            "SELECT id,image_name,melt_start_serial FROM product_images WHERE id=? AND image_type='furnace'",
            (furnace_id,),
        ).fetchone()
        if furnace is None:
            return jsonify({"ok": False, "error": "Furnace not found"}), 404
        previous_serial = furnace["melt_start_serial"]
        _, last_used = next_melt_serial(connection, furnace_id, furnace["melt_start_serial"])
        if start_serial != previous_serial and start_serial <= last_used:
            return jsonify({"ok": False, "error": f"Choose {last_used + 1} or higher; earlier melt numbers are already used"}), 400
        connection.execute(
            "UPDATE product_images SET melt_start_serial=? WHERE id=?",
            (start_serial, furnace_id),
        )
        next_serial, _ = next_melt_serial(connection, furnace_id, start_serial)
    if start_serial != previous_serial:
        record_changes("melt_number_settings", furnace_id, "edit", {"start_serial": previous_serial}, {"start_serial": start_serial})
    return jsonify({"ok": True, "furnace_id": furnace_id, "start_serial": start_serial, "next_serial": next_serial, "next_melt_number": f'{furnace_prefix(furnace["image_name"])}{next_serial}'})

def melt_totals(connection, furnace_id, melt_number):
    rows = connection.execute(
        "SELECT weight FROM weight_captures WHERE furnace_id=? AND melt_number=?",
        (str(furnace_id), melt_number),
    ).fetchall()
    return {"melt_count": len(rows), "melt_total_weight": sum(numeric_weight(row["weight"]) for row in rows)}


def unfinished_melt(connection, furnace_id=None):
    row = connection.execute("""
        SELECT c.furnace_id,c.melt_number,c.melt_serial,
               f.image_name AS furnace_name,f.image_url AS furnace_image_url
        FROM weight_captures c JOIN product_images f ON CAST(f.id AS TEXT)=c.furnace_id
        WHERE f.image_type='furnace' AND c.melt_completed_at IS NULL
          AND c.melt_number IS NOT NULL AND c.melt_serial IS NOT NULL
          AND (? IS NULL OR c.furnace_id=?)
          AND NOT EXISTS (
              SELECT 1 FROM weight_captures done
              WHERE done.furnace_id=c.furnace_id AND done.melt_number=c.melt_number
                AND done.melt_completed_at IS NOT NULL
          )
        ORDER BY c.id DESC LIMIT 1
    """, (str(furnace_id) if furnace_id is not None else None,
          str(furnace_id) if furnace_id is not None else None)).fetchone()
    if row is None:
        return None
    captures = connection.execute(
        "SELECT c.id,c.product_image_id,c.weight,c.captured_at,COALESCE(p.image_name,c.image_name) AS product_name "
        "FROM weight_captures c LEFT JOIN product_images p ON p.id=c.product_image_id "
        "WHERE c.furnace_id=? AND c.melt_number=? ORDER BY c.id",
        (row["furnace_id"], row["melt_number"]),
    ).fetchall()
    return {"furnace_id": row["furnace_id"], "furnace_name": row["furnace_name"],
            "furnace_image_url": row["furnace_image_url"], "melt_number": row["melt_number"],
            "melt_serial": row["melt_serial"], "capture_ids": [item["id"] for item in captures],
            "captures": [dict(item) for item in captures],
            "melt_count": len(captures), "melt_total_weight": sum(numeric_weight(item["weight"]) for item in captures),
            "last_product_id": captures[-1]["product_image_id"]}


@main_bp.get("/api/melts/unfinished")
def get_unfinished_melt():
    furnace_id = request.args.get("furnace_id")
    if furnace_id is not None:
        try: furnace_id = int(furnace_id)
        except ValueError: return jsonify({"ok": False, "error": "Select a valid furnace"}), 400
    with database_connection() as connection:
        melt = unfinished_melt(connection, furnace_id)
    return jsonify({"ok": True, "melt": melt})


def allocation_context(connection, furnace):
    active = unfinished_melt(connection, furnace["id"])
    pending = connection.execute(
        "SELECT * FROM melt_material_allocations WHERE furnace_id=? AND completed_at IS NULL ORDER BY melt_serial DESC LIMIT 1",
        (furnace["id"],),
    ).fetchone()
    serial = active["melt_serial"] if active else pending["melt_serial"] if pending else next_melt_serial(
        connection, furnace["id"], furnace["melt_start_serial"])[0]
    number = active["melt_number"] if active else pending["melt_number"] if pending else f'{furnace_prefix(furnace["image_name"])}{serial}'
    allocation = connection.execute(
        "SELECT * FROM melt_material_allocations WHERE furnace_id=? AND melt_number=?",
        (furnace["id"], number),
    ).fetchone()
    configured = allocation is not None
    rows = connection.execute("""
        SELECT p.id, p.image_name, p.image_url, l.allocated_kg
        FROM product_images p LEFT JOIN melt_material_limits l
          ON l.product_image_id=p.id AND l.furnace_id=p.furnace_id AND l.melt_number=?
        WHERE p.image_type='product' AND p.furnace_id=? ORDER BY p.id
    """, (number, furnace["id"])).fetchall()
    captured = {}
    for row in connection.execute(
        "SELECT product_image_id,weight FROM weight_captures WHERE furnace_id=? AND melt_number=?",
        (str(furnace["id"]), number),
    ):
        product_id = row["product_image_id"]
        captured[product_id] = captured.get(product_id, Decimal(0)) + (weight_amount(row["weight"]) or Decimal(0))
    main_completed_at = allocation["main_completed_at"] if allocation else None
    thresh_row = connection.execute("SELECT threshold_percent FROM melt_threshold_settings WHERE id=1").fetchone()
    threshold_percent = thresh_row["threshold_percent"] if thresh_row and thresh_row["threshold_percent"] is not None else None
    return {"furnace_id": furnace["id"], "melt_number": number, "melt_serial": serial, "configured": configured,
            "main_completed_at": main_completed_at,
            "threshold_percent": threshold_percent,
            "status": "awaiting_verification" if main_completed_at else "allocated" if configured else "not_allocated",
            "total_captured_kg": format(sum(captured.values(), Decimal(0)), "f"),
            "materials": [{**dict(row), "captured_kg": format(captured.get(row["id"], Decimal(0)), "f")}
                          for row in rows]}


@main_bp.route("/api/material-allocations/<int:furnace_id>", methods=["GET", "PUT"])
def material_allocations(furnace_id):
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE" if request.method == "PUT" else "BEGIN")
        furnace = connection.execute(
            "SELECT id,image_name,melt_start_serial FROM product_images WHERE id=? AND image_type='furnace'",
            (furnace_id,),
        ).fetchone()
        if furnace is None:
            return jsonify({"error": "Furnace not found"}), 404
        context = allocation_context(connection, furnace)
        if request.method == "GET":
            return jsonify(context)
        payload = request.get_json(silent=True) or {}
        if payload.get("melt_number") != context["melt_number"]:
            return jsonify({"error": "The melt number has changed. Select the furnace again before saving."}), 409
        materials = payload.get("materials")
        if not isinstance(materials, list):
            return jsonify({"error": "Select materials and their allocated weights"}), 400
        available = {item["id"]: item for item in context["materials"]}
        limits = {}
        try:
            for item in materials:
                if not isinstance(item, dict) or isinstance(item.get("product_image_id"), bool):
                    raise ValueError("Select a valid material")
                product_id = int(item.get("product_image_id"))
                if product_id not in available or product_id in limits:
                    raise ValueError("Select each material once from the chosen furnace")
                limit = threshold_setting(item.get("allocated_kg"), "Allocated weight")
                if limit is None:
                    raise ValueError("Enter an allocated weight for each selected material")
                limits[product_id] = limit
            for product_id, item in available.items():
                if Decimal(item["captured_kg"]) > Decimal(limits.get(product_id, "0")):
                    raise ValueError(f'{item["image_name"]} already has {item["captured_kg"]} kg captured. Its allocation cannot be lower.')
            if context["main_completed_at"] and not any(
                Decimal(limit) > Decimal(available[product_id]["allocated_kg"] or "0")
                for product_id, limit in limits.items()
            ):
                raise ValueError("Increase a material's allocated weight to reopen this melt, or mark it as completed.")
        except (ValueError, TypeError) as error:
            return jsonify({"error": str(error)}), 400
        number = context["melt_number"]
        connection.execute("""
            INSERT INTO melt_material_allocations (furnace_id,melt_number,melt_serial,updated_at) VALUES (?,?,?,?)
            ON CONFLICT(furnace_id,melt_number) DO UPDATE SET updated_at=excluded.updated_at, main_completed_at=NULL
        """, (furnace_id, number, context["melt_serial"], datetime.now().astimezone().isoformat(timespec="seconds")))
        if context["main_completed_at"]:
            connection.execute(
                "UPDATE weight_captures SET melt_completed_at=NULL WHERE furnace_id=? AND melt_number=?",
                (str(furnace_id), number),
            )
        connection.execute("DELETE FROM melt_material_limits WHERE furnace_id=? AND melt_number=?", (furnace_id, number))
        connection.executemany(
            "INSERT INTO melt_material_limits (furnace_id,melt_number,product_image_id,allocated_kg) VALUES (?,?,?,?)",
            [(furnace_id, number, product_id, limit) for product_id, limit in limits.items()],
        )
        result = allocation_context(connection, furnace)
    record_changes("melt_material_allocations", f"{furnace_id}:{number}", "update",
                   {str(item["id"]): item["allocated_kg"] for item in context["materials"]},
                   {str(item["id"]): item["allocated_kg"] for item in result["materials"]})
    return jsonify({"ok": True, **result})


@main_bp.post("/api/material-allocations/<int:furnace_id>/continue")
def continue_material_allocation(furnace_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Select the melt to continue"}), 400
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        furnace = connection.execute(
            "SELECT id,image_name,melt_start_serial FROM product_images WHERE id=? AND image_type='furnace'",
            (furnace_id,),
        ).fetchone()
        if furnace is None:
            return jsonify({"error": "Furnace not found"}), 404
        context = allocation_context(connection, furnace)
        if (payload.get("melt_number") != context["melt_number"] or not context["main_completed_at"]
                or payload.get("main_completed_at") != context["main_completed_at"]):
            return jsonify({"error": "The melt has changed. Reload its allocation before continuing."}), 409
        number = context["melt_number"]
        connection.execute("""UPDATE melt_material_allocations SET main_completed_at=NULL,updated_at=?
            WHERE furnace_id=? AND melt_number=? AND completed_at IS NULL""",
            (datetime.now().astimezone().isoformat(timespec="milliseconds"), furnace_id, number))
        connection.execute("UPDATE weight_captures SET melt_completed_at=NULL WHERE furnace_id=? AND melt_number=?",
                           (str(furnace_id), number))
        result = allocation_context(connection, furnace)
    record_changes("melt_material_allocations", f"{furnace_id}:{number}", "continue",
                   {"main_completed_at": context["main_completed_at"]}, {"main_completed_at": None})
    return jsonify({"ok": True, **result})


@main_bp.post("/api/material-allocations/<int:furnace_id>/complete")
def complete_material_allocation(furnace_id):
    payload = request.get_json(silent=True) or {}
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        furnace = connection.execute(
            "SELECT id,image_name,melt_start_serial FROM product_images WHERE id=? AND image_type='furnace'",
            (furnace_id,),
        ).fetchone()
        if furnace is None:
            return jsonify({"error": "Furnace not found"}), 404
        context = allocation_context(connection, furnace)
        if payload.get("melt_number") != context["melt_number"] or not context["main_completed_at"]:
            return jsonify({"error": "Complete this melt on the Main Screen before verifying it."}), 409
        if payload.get("main_completed_at") != context["main_completed_at"]:
            return jsonify({"error": "The melt has changed. Reload its allocation before verifying."}), 409
        completed_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        connection.execute(
            "UPDATE melt_material_allocations SET completed_at=?,updated_at=? WHERE furnace_id=? AND melt_number=?",
            (completed_at, completed_at, furnace_id, context["melt_number"]),
        )
        result = allocation_context(connection, furnace)
    record_changes("melt_material_allocations", f'{furnace_id}:{context["melt_number"]}', "complete",
                   {"completed_at": None}, {"completed_at": completed_at})
    return jsonify({"ok": True, "completed_melt_number": context["melt_number"], **result})

@main_bp.post("/api/weight-captures")
def create_weight_capture():
    payload = request.get_json(silent=True) or {}; weight = str(payload.get("weight", "")).strip()
    try: image_id = int(payload.get("product_image_id"))
    except (TypeError, ValueError): return jsonify({"ok": False, "error": "Select a valid product image"}), 400
    try: furnace_id=int(payload.get("furnace_id"))
    except (TypeError,ValueError): return jsonify({"ok": False, "error": "Select a valid furnace before selecting an image"}), 400
    if not weight or weight in ("----", "------") or not weight.replace("-", "").strip(): return jsonify({"ok": False, "error": "Wait for a live weight before selecting an image"}), 400
    amount = Decimal(weight) if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", weight) else None
    if amount is None or amount <= 0:
        return jsonify({"ok": False, "error": "Weight must be greater than zero to capture"}), 400
    scale = monitor.snapshot()
    if not scale["scale_connected"]:
        return jsonify({"ok": False, "error": "Scale disconnected. Wait for a live weight before capturing."}), 409
    if not scale["weight_stable"] or abs(Decimal(scale["weight"]) - amount) > abs(Decimal(scale["weight"])) * Decimal("0.10"):
        return jsonify({"ok": False, "error": "Wait for the weight to remain within +/-10% for 2 seconds before capturing."}), 409
    weight = scale["weight"]
    amount = Decimal(weight)
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        furnace=connection.execute("SELECT id,image_name AS name,image_url,melt_start_serial FROM product_images WHERE id=? AND image_type='furnace'",(furnace_id,)).fetchone()
        if furnace is None: return jsonify({"ok": False, "error": "The selected furnace no longer exists"}),404
        image = connection.execute("SELECT id,image_name,image_url FROM product_images WHERE id=? AND image_type='product' AND furnace_id=?", (image_id,furnace_id)).fetchone()
        if image is None: return jsonify({"ok": False, "error": "The selected product image no longer exists"}), 404
        context = allocation_context(connection, {"id": furnace_id, "image_name": furnace["name"],
                                                  "melt_start_serial": furnace["melt_start_serial"]})
        if not context["configured"]:
            return jsonify({"ok": False, "code": "allocation_required", "error":
                "Save Melt Material Allocation for this furnace and melt before capturing weight. Contact admin."}), 409
        if context["main_completed_at"]:
            return jsonify({"ok": False, "code": "allocation_required", "error":
                f'Melt {context["melt_number"]} is awaiting allocation verification. Contact admin.'}), 409
        melt_number = str(payload.get("melt_number", "")).strip().upper()
        try: melt_serial = int(payload.get("melt_serial")) if payload.get("melt_serial") not in (None, "") else None
        except (TypeError, ValueError): melt_serial = None
        active = unfinished_melt(connection, furnace_id)
        if active:
            if (melt_number and melt_number != active["melt_number"]) or (melt_serial is not None and melt_serial != active["melt_serial"]):
                return jsonify({"ok": False, "error": "The active melt has changed. Reload the Main Screen to continue."}), 409
            melt_number, melt_serial = active["melt_number"], active["melt_serial"]
        elif melt_number or melt_serial is not None:
            return jsonify({"ok": False, "error": "This melt is no longer open. Reload the Main Screen before capturing."}), 409
        else:
            melt_serial, melt_number = context["melt_serial"], context["melt_number"]
        allocation = connection.execute(
            "SELECT 1 FROM melt_material_allocations WHERE furnace_id=? AND melt_number=?",
            (furnace_id, melt_number),
        ).fetchone()
        if allocation:
            material = connection.execute(
                "SELECT allocated_kg FROM melt_material_limits WHERE furnace_id=? AND melt_number=? AND product_image_id=?",
                (furnace_id, melt_number, image_id),
            ).fetchone()
            if material is None:
                return jsonify({"ok": False, "code": "allocation_exceeded", "error":
                    f'{image["image_name"]} is not allocated to melt {melt_number}. Contact admin.'}), 409
            rows = connection.execute(
                "SELECT weight FROM weight_captures WHERE furnace_id=? AND melt_number=? AND product_image_id=?",
                (str(furnace_id), melt_number, image_id),
            ).fetchall()
            material_total = sum((weight_amount(row["weight"]) or Decimal(0) for row in rows), Decimal(0))
            base_allocated = Decimal(material["allocated_kg"])
            thresh_row = connection.execute("SELECT threshold_percent FROM melt_threshold_settings WHERE id=1").fetchone()
            thresh_pct = Decimal(thresh_row["threshold_percent"]) if thresh_row and thresh_row["threshold_percent"] is not None else Decimal(0)
            limit = base_allocated * (Decimal(1) + thresh_pct / Decimal(100))
            if material_total + amount > limit:
                def clean_dec(d):
                    s = format(d, "f")
                    return s.rstrip("0").rstrip(".") if "." in s else s

                if thresh_pct > 0:
                    error_msg = (
                        f'{image["image_name"]} in melt {melt_number} would total {clean_dec(material_total + amount)} kg, '
                        f'above the {clean_dec(limit)} kg limit ({clean_dec(base_allocated)} kg allocated + {clean_dec(thresh_pct)}% threshold). Contact admin.'
                    )
                else:
                    error_msg = (
                        f'{image["image_name"]} in melt {melt_number} would total {clean_dec(material_total + amount)} kg, '
                        f'above its allocated {clean_dec(limit)} kg. Contact admin.'
                    )
                return jsonify({"ok": False, "code": "allocation_exceeded", "error": error_msg}), 409
        settings = connection.execute(
            "SELECT individual_threshold_kg, melt_threshold_kg FROM melt_threshold_settings WHERE id=1"
        ).fetchone()
        if settings and settings["individual_threshold_kg"] is not None:
            limit = Decimal(settings["individual_threshold_kg"])
            if amount > limit:
                return jsonify({"ok": False, "code": "threshold_exceeded", "error":
                    f"Individual weight {amount} kg exceeds the {limit} kg limit. Contact admin."}), 409
        if settings and settings["melt_threshold_kg"] is not None:
            limit = Decimal(settings["melt_threshold_kg"])
            rows = connection.execute(
                "SELECT weight FROM weight_captures WHERE furnace_id=? AND melt_number=?",
                (str(furnace_id), melt_number),
            ).fetchall()
            current_total = sum((weight_amount(row["weight"]) or Decimal(0) for row in rows), Decimal(0))
            if current_total + amount > limit:
                return jsonify({"ok": False, "code": "threshold_exceeded", "error":
                    f"Melt {melt_number} would total {current_total + amount} kg, above the {limit} kg limit. Contact admin."}), 409
        captured_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        cursor = connection.execute("INSERT INTO weight_captures (product_image_id,image_name,image_url,weight,furnace_id,furnace_name,furnace_image_url,melt_number,melt_serial,captured_at,captured_by_user_id,captured_by_username) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (image["id"],image["image_name"],image["image_url"],weight,str(furnace_id),furnace["name"],furnace["image_url"],melt_number,melt_serial,captured_at,session["user_id"],session["username"]))
        totals = melt_totals(connection, furnace_id, melt_number)
        unfinished = unfinished_melt(connection, furnace_id)
        capture_ids = unfinished["capture_ids"]
        display = connection.execute("SELECT success_display_seconds FROM capture_display_settings WHERE id=1").fetchone()
    return jsonify({"ok": True,"id":cursor.lastrowid,"image_name":image["image_name"],"image_url":image["image_url"],"weight":weight,"furnace_id":furnace_id,"furnace_name":furnace["name"],"furnace_image_url":furnace["image_url"],"melt_number":melt_number,"melt_serial":melt_serial,"capture_ids":capture_ids,"captures":unfinished["captures"],**totals,"captured_at":captured_at,"success_display_seconds":display["success_display_seconds"] if display else 10}), 201

@main_bp.post("/api/melts/complete")
def complete_melt():
    payload = request.get_json(silent=True) or {}
    try: furnace_id = int(payload.get("furnace_id"))
    except (TypeError, ValueError): return jsonify({"ok": False, "error": "Select a valid furnace"}), 400
    melt_number = str(payload.get("melt_number", "")).strip().upper()
    capture_ids = payload.get("capture_ids") or []
    if not melt_number: return jsonify({"ok": False, "error": "No active melt to complete"}), 400
    if not isinstance(capture_ids, list) or not capture_ids: return jsonify({"ok": False, "error": "Add at least one product before completing the melt"}), 400
    try: capture_ids = [int(item) for item in capture_ids]
    except (TypeError, ValueError): return jsonify({"ok": False, "error": "Invalid melt captures"}), 400
    if len(set(capture_ids)) != len(capture_ids): return jsonify({"ok": False, "error": "Invalid melt captures"}), 400
    completed_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT id,weight,melt_completed_at FROM weight_captures WHERE furnace_id=? AND melt_number=?",
            (str(furnace_id), melt_number),
        ).fetchall()
        if not rows or any(row["melt_completed_at"] is not None for row in rows):
            return jsonify({"ok": False, "error": "This melt is no longer open. Reload the Main Screen."}), 409
        if {row["id"] for row in rows} != set(capture_ids):
            return jsonify({"ok": False, "error": "The melt captures have changed. Reload the Main Screen before completing."}), 409
        connection.execute(
            "UPDATE weight_captures SET melt_completed_at=? WHERE furnace_id=? AND melt_number=?",
            (completed_at, str(furnace_id), melt_number),
        )
        total_weight = sum(numeric_weight(row["weight"]) for row in rows)
        connection.execute(
            "UPDATE melt_material_allocations SET main_completed_at=?,updated_at=? WHERE furnace_id=? AND melt_number=? AND completed_at IS NULL",
            (completed_at, completed_at, furnace_id, melt_number),
        )
    return jsonify({"ok": True, "melt_number": melt_number, "melt_count": len(rows), "melt_total_weight": total_weight, "melt_completed_at": completed_at})

@main_bp.post("/api/weight-captures/<int:capture_id>/cancel")
def cancel_weight_capture(capture_id):
    with database_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        capture = connection.execute("SELECT id,captured_by_user_id,captured_at,melt_completed_at FROM weight_captures WHERE id=?", (capture_id,)).fetchone()
        if capture is None: return jsonify({"ok":False,"error":"Capture not found or already cancelled"}),404
        if capture["captured_by_user_id"] != session["user_id"]: return jsonify({"ok":False,"error":"You can only cancel your own capture"}),403
        if capture["melt_completed_at"] is not None: return jsonify({"ok":False,"error":"This melt is already completed"}),409
        display = connection.execute("SELECT success_display_seconds FROM capture_display_settings WHERE id=1").fetchone()
        cancellation_seconds = max(15, (display["success_display_seconds"] if display else 10) + 2)
        captured_time=datetime.fromisoformat(capture["captured_at"])
        if (datetime.now().astimezone()-captured_time).total_seconds()>cancellation_seconds: return jsonify({"ok":False,"error":"The cancellation period has expired"}),400
        connection.execute("DELETE FROM weight_captures WHERE id=?",(capture_id,))
    return jsonify({"ok":True,"id":capture_id})
