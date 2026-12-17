"""Module 4 service layer: HV Service Bay Scheduling, 4-Gate UF-2 Conflict Validator & Execution (Processes 4.1–4.5)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from flask import current_app

from core.audit import log_audit
from core.database import db_connection, next_prefixed_id
from core.validators import parse_date, parse_int, too_long

VALID_WORK_STATUSES = (
    "Booked",
    "Diagnostic",
    "Waiting for Parts",
    "Repairing",
    "QC Testing",
    "Ready",
    "Cancelled",
)
EXECUTION_WORK_STATUSES = (
    "Booked",
    "Diagnostic",
    "Waiting for Parts",
    "Repairing",
    "QC Testing",
    "Ready",
)
ACTIVE_QUEUE_STATUSES = ("Diagnostic", "Repairing", "QC Testing")
VALID_QC_RESULTS = ("Pending", "Passed", "Failed")
OPERATING_START_HOUR = 8
OPERATING_END_HOUR = 18
SCAN_HORIZON_DAYS = 7


def _parse_datetime(value: object) -> datetime | None:
    """Parse a datetime object or string (YYYY-MM-DD HH:MM, ISO T, or with seconds)."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.replace(tzinfo=None)
        return value.replace(second=0, microsecond=0) if value.microsecond else value
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _compute_tat(
    *,
    h_base: float,
    req_cert: int,
    tech_cert: int,
    q_active: int,
) -> dict:
    """Compute Gate 2 Dynamic TAT breakdown and proficiency factor using Decimal ROUND_HALF_UP."""
    diff = tech_cert - req_cert
    if diff >= 2:
        eta_cert_d = Decimal("0.80")
    elif diff == 1:
        eta_cert_d = Decimal("0.90")
    else:
        eta_cert_d = Decimal("1.00")

    h_base_d = Decimal(str(h_base))
    h_safety_d = {1: Decimal("0.00"), 2: Decimal("0.50"), 3: Decimal("1.00")}.get(req_cert, Decimal("0.00"))
    h_queue_d = (Decimal("0.50") * Decimal(q_active)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    tat_d = ((h_base_d * eta_cert_d) + h_safety_d + h_queue_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "h_base": float(h_base_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "eta_cert": float(eta_cert_d),
        "h_safety": float(h_safety_d),
        "q_active": q_active,
        "h_queue": float(h_queue_d),
        "tat_hours": float(tat_d),
    }


def _count_same_day_active_queue(conn, target_date: date, bay_id: str, technician_id: str) -> int:
    """Count distinct active WOs (Diagnostic/Repairing/QC Testing) on target_date for bay or tech."""
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT workorder_id) AS cnt
        FROM work_order
        WHERE work_status IN ('Diagnostic', 'Repairing', 'QC Testing')
          AND DATE(start_datetime) = %s
          AND (bay_id = %s OR technician_id = %s)
        """,
        (target_date, bay_id, technician_id),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def _find_overlaps(
    active_wos: list[dict],
    *,
    start_req: datetime,
    end_req: datetime,
    bay_id: str,
    technician_id: str,
    vehicle_id: str,
) -> list[dict]:
    """Return Gate 3 interval overlap conflicts across bay_id, technician_id, and vehicle_id."""
    conflicts: list[dict] = []
    for wo in active_wos:
        s_i = wo["start_datetime"]
        e_i = wo["est_completion_datetime"]
        if not (start_req < e_i and end_req > s_i):
            continue
        reasons = []
        if wo["bay_id"] == bay_id:
            reasons.append(f"Bay Overlap Conflict on {bay_id}")
        if wo["technician_id"] == technician_id:
            reasons.append(f"Technician Overlap Conflict on {technician_id}")
        if wo["vehicle_id"] == vehicle_id:
            reasons.append(f"Vehicle Overlap Conflict on {vehicle_id}")
        if reasons:
            conflicts.append(
                {
                    "workorder_id": wo["workorder_id"],
                    "work_status": wo["work_status"],
                    "bay_id": wo["bay_id"],
                    "technician_id": wo["technician_id"],
                    "vehicle_id": wo["vehicle_id"],
                    "start_datetime": s_i,
                    "est_completion_datetime": e_i,
                    "reason": "; ".join(reasons)
                    + f" (overlaps {wo['workorder_id']} {s_i.strftime('%H:%M')}–{e_i.strftime('%H:%M')})",
                }
            )
    return conflicts


def _recommend_top_slots(
    conn,
    *,
    vehicle_id: str,
    req_cert: int,
    h_base: float,
    anchor_dt: datetime,
) -> list[dict]:
    """Gate 4: Scan 30-min increments within 08:00–18:00 over 7 days for Top 3 conflict-free slots."""
    bays = conn.execute(
        """
        SELECT bay_id, bay_name, min_cert_required, bay_status
        FROM service_bay
        WHERE bay_status IN ('Available', 'Occupied')
          AND min_cert_required >= %s
        ORDER BY min_cert_required ASC, bay_id ASC
        """,
        (req_cert,),
    ).fetchall()

    techs = conn.execute(
        """
        SELECT technician_id, tech_name, cert_level, tech_status
        FROM technician
        WHERE tech_status = 'Active'
          AND cert_level >= %s
        ORDER BY cert_level ASC, technician_id ASC
        """,
        (req_cert,),
    ).fetchall()

    if not bays or not techs:
        return []

    if anchor_dt.date() > date(9999, 12, 20):
        return []

    horizon_start = datetime.combine(anchor_dt.date(), time(0, 0))
    horizon_end = horizon_start + timedelta(days=SCAN_HORIZON_DAYS + 1)
    active_wos = conn.execute(
        """
        SELECT workorder_id, vehicle_id, bay_id, technician_id,
               start_datetime, est_completion_datetime, work_status
        FROM work_order
        WHERE work_status NOT IN ('Ready', 'Cancelled')
          AND est_completion_datetime > %s
          AND start_datetime < %s
        ORDER BY start_datetime ASC
        """,
        (horizon_start, horizon_end),
    ).fetchall()

    recommendations: list[dict] = []
    for day_offset in range(SCAN_HORIZON_DAYS):
        day_date = anchor_dt.date() + timedelta(days=day_offset)
        day_open = datetime.combine(day_date, time(OPERATING_START_HOUR, 0))
        day_close = datetime.combine(day_date, time(OPERATING_END_HOUR, 0))

        slot_start = max(day_open, anchor_dt) if day_offset == 0 else day_open
        # Snap up to next 30-minute boundary if not already on :00 or :30
        minute_mod = slot_start.minute % 30
        if minute_mod != 0 or slot_start.second != 0:
            slot_start = slot_start.replace(second=0, microsecond=0) + timedelta(
                minutes=(30 - minute_mod)
            )

        while slot_start < day_close:
            for bay in bays:
                for tech in techs:
                    q_active = sum(
                        1
                        for wo in active_wos
                        if wo["work_status"] in ACTIVE_QUEUE_STATUSES
                        and wo["start_datetime"].date() == day_date
                        and (
                            wo["bay_id"] == bay["bay_id"]
                            or wo["technician_id"] == tech["technician_id"]
                        )
                    )
                    tat_info = _compute_tat(
                        h_base=h_base,
                        req_cert=req_cert,
                        tech_cert=int(tech["cert_level"]),
                        q_active=q_active,
                    )
                    slot_end = slot_start + timedelta(hours=tat_info["tat_hours"])
                    if slot_end > day_close:
                        continue
                    conflicts = _find_overlaps(
                        active_wos,
                        start_req=slot_start,
                        end_req=slot_end,
                        bay_id=bay["bay_id"],
                        technician_id=tech["technician_id"],
                        vehicle_id=vehicle_id,
                    )
                    if not conflicts:
                        recommendations.append(
                            {
                                "start_datetime": slot_start,
                                "est_completion": slot_end,
                                "start_str": slot_start.strftime("%Y-%m-%d %H:%M"),
                                "end_str": slot_end.strftime("%H:%M"),
                                "bay_id": bay["bay_id"],
                                "bay_name": bay["bay_name"],
                                "technician_id": tech["technician_id"],
                                "tech_name": tech["tech_name"],
                                "tech_cert_level": int(tech["cert_level"]),
                                "tat_hours": tat_info["tat_hours"],
                            }
                        )
                        if len(recommendations) >= 3:
                            return recommendations
            slot_start += timedelta(minutes=30)

    return recommendations


def validate_work_order_slot(
    *,
    vehicle_id: str,
    servicepkg_id: str,
    bay_id: str,
    technician_id: str,
    start_datetime: object,
    conn=None,
) -> tuple[bool, str, str, dict]:
    """Process 4.5 (UF-2): 4-Gate Bay Capacity, Certification & Turnaround Conflict Validator."""
    clean_veh = (vehicle_id or "").strip()
    clean_pkg = (servicepkg_id or "").strip()
    clean_bay = (bay_id or "").strip()
    clean_tech = (technician_id or "").strip()
    start_dt = _parse_datetime(start_datetime)

    if not all([clean_veh, clean_pkg, clean_bay, clean_tech]) or start_dt is None:
        return (
            False,
            "ERR-4.5",
            "[ERR-4.5] Vehicle, Service Package, Service Bay, Technician, and valid Start_DateTime (YYYY-MM-DD HH:MM) are required.",
            {"gate1": {"passed": False, "errors": ["Missing required scheduling parameters."]}, "gate4_recommendations": []},
        )

    with db_connection(current_app.config, conn=conn) as c:
        vehicle = c.execute(
            """
            SELECT v.vehicle_id, v.plate_no, v.vehicle_make, v.vehicle_model, v.vehicle_status,
                   cust.account_status
            FROM vehicle v
            JOIN customer cust ON cust.customer_id = v.customer_id
            WHERE v.vehicle_id = %s
            """,
            (clean_veh,),
        ).fetchone()
        pkg = c.execute(
            """
            SELECT servicepkg_id, package_name, required_cert_level, estimated_labor_hours, package_status
            FROM service_package WHERE servicepkg_id = %s
            """,
            (clean_pkg,),
        ).fetchone()
        bay = c.execute(
            """
            SELECT bay_id, bay_name, min_cert_required, bay_status, max_voltage_rating_v
            FROM service_bay WHERE bay_id = %s
            """,
            (clean_bay,),
        ).fetchone()
        tech = c.execute(
            """
            SELECT technician_id, tech_name, cert_level, tech_status
            FROM technician WHERE technician_id = %s
            """,
            (clean_tech,),
        ).fetchone()

        if not vehicle or not pkg or not bay or not tech:
            missing = []
            if not vehicle:
                missing.append(f"Vehicle '{clean_veh}'")
            if not pkg:
                missing.append(f"Service Package '{clean_pkg}'")
            if not bay:
                missing.append(f"Service Bay '{clean_bay}'")
            if not tech:
                missing.append(f"Technician '{clean_tech}'")
            return (
                False,
                "ERR-4.5",
                f"[ERR-4.5] Referenced entity not found: {', '.join(missing)}.",
                {"gate1": {"passed": False, "errors": missing}, "gate4_recommendations": []},
            )

        req_cert = int(pkg["required_cert_level"])
        tech_cert = int(tech["cert_level"])
        bay_cert = int(bay["min_cert_required"])
        h_base = float(pkg["estimated_labor_hours"])

        # Gate 1: Safety Certification & Bay Readiness
        gate1_errors: list[str] = []
        permanently_ineligible = False
        if vehicle["vehicle_status"] in ("Sold", "Decommissioned"):
            gate1_errors.append(
                f"Vehicle {clean_veh} has status '{vehicle['vehicle_status']}' and cannot be scheduled."
            )
            permanently_ineligible = True
        if vehicle["account_status"] != "Active":
            gate1_errors.append(
                f"Customer for Vehicle {clean_veh} is '{vehicle['account_status']}' (must be Active)."
            )
            permanently_ineligible = True
        if pkg["package_status"] != "Active":
            gate1_errors.append(
                f"Service Package {clean_pkg} is '{pkg['package_status']}' (must be Active)."
            )
            permanently_ineligible = True
        if tech["tech_status"] != "Active":
            gate1_errors.append(
                f"Technician {clean_tech} ({tech['tech_name']}) is '{tech['tech_status']}' (must be Active)."
            )
        if tech_cert < req_cert:
            gate1_errors.append(
                f"Safety Certification Mismatch: Tech {clean_tech} (Level {tech_cert}) is not qualified for Level {req_cert} {pkg['package_name']}."
            )
        if bay["bay_status"] not in ("Available", "Occupied"):
            gate1_errors.append(
                f"Bay {clean_bay} ({bay['bay_name']}) is '{bay['bay_status']}' and unavailable for dispatch."
            )
        if bay_cert < req_cert:
            gate1_errors.append(
                f"Bay Isolation Mismatch: Bay {clean_bay} (Min Cert L{bay_cert}) cannot support Level {req_cert} {pkg['package_name']}."
            )
        day_open = datetime.combine(start_dt.date(), time(OPERATING_START_HOUR, 0))
        day_close = datetime.combine(start_dt.date(), time(OPERATING_END_HOUR, 0))
        if start_dt < day_open or start_dt >= day_close:
            gate1_errors.append(
                f"Start_DateTime {start_dt.strftime('%Y-%m-%d %H:%M')} is outside workshop operating hours (08:00–18:00 MYT)."
            )

        gate1_passed = len(gate1_errors) == 0

        # Gate 2: Dynamic TAT Calculation
        q_active = _count_same_day_active_queue(c, start_dt.date(), clean_bay, clean_tech)
        tat_info = _compute_tat(
            h_base=h_base,
            req_cert=req_cert,
            tech_cert=tech_cert,
            q_active=q_active,
        )
        try:
            est_completion = start_dt + timedelta(hours=tat_info["tat_hours"])
        except OverflowError:
            return (
                False,
                "ERR-4.5",
                "[ERR-4.5] Start_DateTime exceeds supported calendar range.",
                {"gate1": {"passed": False, "errors": ["Start_DateTime out of range."]}, "gate4_recommendations": []},
            )
        if est_completion > day_close or est_completion.date() != start_dt.date():
            gate1_errors.append(
                f"Estimated completion {est_completion.strftime('%Y-%m-%d %H:%M')} exceeds workshop closing hour (18:00 MYT)."
            )
            gate1_passed = False

        # Gate 3: Interval Overlap Detection across Bay, Technician, and Vehicle
        active_wos = c.execute(
            """
            SELECT workorder_id, vehicle_id, bay_id, technician_id,
                   start_datetime, est_completion_datetime, work_status
            FROM work_order
            WHERE work_status NOT IN ('Ready', 'Cancelled')
            ORDER BY start_datetime ASC
            """
        ).fetchall()
        conflicts = _find_overlaps(
            active_wos,
            start_req=start_dt,
            end_req=est_completion,
            bay_id=clean_bay,
            technician_id=clean_tech,
            vehicle_id=clean_veh,
        )
        gate3_passed = len(conflicts) == 0

        # Gate 4: Recommender on Gate 1 or Gate 3 failure (only if vehicle/customer/package eligible)
        recommendations: list[dict] = []
        if (not gate1_passed or not gate3_passed) and not permanently_ineligible:
            recommendations = _recommend_top_slots(
                c,
                vehicle_id=clean_veh,
                req_cert=req_cert,
                h_base=h_base,
                anchor_dt=start_dt,
            )

        payload = {
            "vehicle": dict(vehicle),
            "service_package": dict(pkg),
            "service_bay": dict(bay),
            "technician": dict(tech),
            "start_datetime": start_dt,
            "est_completion": est_completion,
            "gate1": {"passed": gate1_passed, "errors": gate1_errors},
            "gate2": tat_info,
            "gate3": {"passed": gate3_passed, "conflicts": conflicts},
            "gate4_recommendations": recommendations,
        }

        if not gate1_passed:
            return False, "ERR-4.5", f"[ERR-4.5] {' '.join(gate1_errors)}", payload

        if not gate3_passed:
            conflict_text = "; ".join(item["reason"] for item in conflicts)
            rec_hint = ""
            if recommendations:
                top = recommendations[0]
                rec_hint = f" Recommended next conflict-free slot: {top['start_str']}–{top['end_str']} ({top['bay_id']}, {top['technician_id']})."
            return False, "ERR-4.5", f"[ERR-4.5] {conflict_text}.{rec_hint}", payload

        return (
            True,
            "OK-4.5",
            (
                f"[OK-4.5] Slot Approved! TAT = {tat_info['tat_hours']:.2f} hrs "
                f"({tat_info['eta_cert']:.2f}x proficiency + {tat_info['h_safety']:.2f}h safety "
                f"+ {tat_info['h_queue']:.2f}h queue), Est. Completion: {est_completion.strftime('%Y-%m-%d %H:%M')}."
            ),
            payload,
        )


def schedule_work_order(
    *,
    vehicle_id: str,
    servicepkg_id: str,
    bay_id: str,
    technician_id: str,
    start_datetime: object,
    diagnostic_notes: str = "",
    staff_id: str = "STF-001",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 4.1: Validate via UF-2 (Process 4.5), insert Booked WO, and set Vehicle In_Workshop."""
    clean_veh = (vehicle_id or "").strip()
    clean_pkg = (servicepkg_id or "").strip()
    clean_bay = (bay_id or "").strip()
    clean_tech = (technician_id or "").strip()

    with db_connection(current_app.config, conn=conn) as c:
        with c.transaction():
            # Serialize concurrent scheduling on the same bay, technician, or vehicle in sorted order
            for lock_key in sorted({f"m4_bay:{clean_bay}", f"m4_tech:{clean_tech}", f"m4_veh:{clean_veh}"}):
                c.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':' || %s))", (lock_key,))

            ok, _code, msg, payload = validate_work_order_slot(
                vehicle_id=clean_veh,
                servicepkg_id=clean_pkg,
                bay_id=clean_bay,
                technician_id=clean_tech,
                start_datetime=start_datetime,
                conn=c,
            )
            if not ok:
                return False, "ERR-4.1", msg.replace("[ERR-4.5]", "[ERR-4.1]"), payload

            start_dt = payload["start_datetime"]
            est_completion = payload["est_completion"]
            clean_notes = (diagnostic_notes or "").strip() or None

            wo_id = next_prefixed_id(
                c, "work_order", "workorder_id", f"WO-{start_dt.year}-", 4, start_num=100
            )
            c.execute(
                """
                INSERT INTO work_order (
                    workorder_id, vehicle_id, servicepkg_id, bay_id, technician_id,
                    start_datetime, est_completion_datetime, work_status, diagnostic_notes, qc_result
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'Booked', %s, 'Pending')
                """,
                (
                    wo_id,
                    clean_veh,
                    clean_pkg,
                    clean_bay,
                    clean_tech,
                    start_dt,
                    est_completion,
                    clean_notes,
                ),
            )
            c.execute(
                "UPDATE vehicle SET vehicle_status = 'In_Workshop' WHERE vehicle_id = %s",
                (clean_veh,),
            )
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M4",
                action_type="CREATE_WORK_ORDER",
                entity_type="work_order",
                entity_id=wo_id,
                new_value=(
                    f"Vehicle={clean_veh}, Pkg={clean_pkg}, "
                    f"Bay={clean_bay}, Tech={clean_tech}, "
                    f"Start={start_dt.strftime('%Y-%m-%d %H:%M')}"
                ),
                remarks=f"TAT={payload['gate2']['tat_hours']:.2f}h",
            )

        payload["workorder_id"] = wo_id
        return (
            True,
            "OK-4.1",
            f"[OK-4.1] {wo_id} scheduled (Est. End: {est_completion.strftime('%Y-%m-%d %H:%M')}).",
            payload,
        )


def _attach_gantt_geometry(work_orders: list[dict]) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
    """Compute clamped 08:00–18:00 Gantt percentages, 30-min buffer, and per-(date, bay) lanes."""
    window_mins = float((OPERATING_END_HOUR - OPERATING_START_HOUR) * 60)
    bay_date_lane_ends: dict[tuple[str, str], list[float]] = {}

    for wo in work_orders:
        start_dt = wo["start_datetime"]
        end_dt = wo["est_completion_datetime"]
        sched_date = start_dt.date().isoformat()
        wo["schedule_date"] = sched_date
        start_mins = (start_dt.hour - OPERATING_START_HOUR) * 60 + start_dt.minute
        if end_dt.date() > start_dt.date():
            end_mins = int(window_mins)
        else:
            end_mins = (end_dt.hour - OPERATING_START_HOUR) * 60 + end_dt.minute

        clamped_start = max(0.0, min(window_mins, float(start_mins)))
        clamped_end = max(clamped_start, min(window_mins, float(end_mins)))

        left_pct = round((clamped_start / window_mins) * 100.0, 2)
        width_pct = round(((clamped_end - clamped_start) / window_mins) * 100.0, 2)

        buf_end = min(window_mins, clamped_end + 30.0) if clamped_end < window_mins else clamped_end
        buf_left_pct = round((clamped_end / window_mins) * 100.0, 2)
        buf_width_pct = round(((buf_end - clamped_end) / window_mins) * 100.0, 2)

        wo["left_pct"] = left_pct
        wo["width_pct"] = width_pct
        wo["buffer_left_pct"] = buf_left_pct
        wo["buffer_width_pct"] = buf_width_pct

        if wo["work_status"] == "Cancelled":
            wo["gantt_lane"] = 0
            continue

        lanes = bay_date_lane_ends.setdefault((sched_date, wo["bay_id"]), [])
        assigned_lane = None
        for idx, lane_end in enumerate(lanes):
            if clamped_start >= lane_end - 0.01:
                assigned_lane = idx
                lanes[idx] = buf_end
                break
        if assigned_lane is None:
            assigned_lane = len(lanes)
            lanes.append(buf_end)
        wo["gantt_lane"] = assigned_lane

    bay_date_lanes = {k: max(1, len(v)) for k, v in bay_date_lane_ends.items()}
    bay_lanes: dict[str, int] = {}
    for (_d, bid), cnt in bay_date_lanes.items():
        bay_lanes[bid] = max(bay_lanes.get(bid, 1), cnt)
    return bay_lanes, bay_date_lanes


def get_schedule_and_workloads(
    *,
    date_str: str = "",
    bay_id: str = "All",
    technician_id: str = "All",
    work_status: str = "All",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 4.2: Retrieve Work Orders joined with Vehicle/Customer/Package/Bay/Tech + workloads."""
    clean_date = (date_str or "").strip()
    parsed_date: date | None = None
    if clean_date:
        parsed_date = parse_date(clean_date)
        if parsed_date is None:
            return (
                False,
                "ERR-4.2",
                "[ERR-4.2] Invalid date format; please select YYYY-MM-DD.",
                None,
            )

    clean_bay = (bay_id or "All").strip()
    clean_tech = (technician_id or "All").strip()
    clean_status = (work_status or "All").strip()
    if clean_status != "All" and clean_status not in VALID_WORK_STATUSES:
        return (
            False,
            "ERR-4.2",
            f"[ERR-4.2] Invalid Work_Status filter '{clean_status}'.",
            None,
        )

    where_clauses = ["1=1"]
    params: list[object] = []
    if parsed_date is not None:
        where_clauses.append("DATE(wo.start_datetime) = %s")
        params.append(parsed_date)
    if clean_bay != "All":
        where_clauses.append("wo.bay_id = %s")
        params.append(clean_bay)
    if clean_tech != "All":
        where_clauses.append("wo.technician_id = %s")
        params.append(clean_tech)
    if clean_status != "All":
        where_clauses.append("wo.work_status = %s")
        params.append(clean_status)

    where_sql = " AND ".join(where_clauses)

    with db_connection(current_app.config, conn=conn) as c:
        work_orders = c.execute(
            f"""
            SELECT wo.workorder_id, wo.vehicle_id, wo.servicepkg_id, wo.bay_id, wo.technician_id,
                   wo.start_datetime, wo.est_completion_datetime, wo.actual_completion_datetime,
                   wo.work_status, wo.diagnostic_notes, wo.qc_result, wo.qc_remarks,
                   v.plate_no, v.vehicle_make, v.vehicle_model, v.vehicle_status,
                   cust.owner_name,
                   sp.package_name, sp.required_cert_level, sp.estimated_labor_hours,
                   sb.bay_name, sb.bay_type, sb.min_cert_required, sb.bay_status,
                   t.tech_name, t.cert_level AS tech_cert_level
            FROM work_order wo
            JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
            JOIN customer cust ON cust.customer_id = v.customer_id
            JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
            JOIN service_bay sb ON sb.bay_id = wo.bay_id
            JOIN technician t ON t.technician_id = wo.technician_id
            WHERE {where_sql}
            ORDER BY wo.start_datetime ASC, wo.workorder_id ASC
            """,
            params,
        ).fetchall()

        bays = c.execute(
            """
            SELECT sb.bay_id, sb.bay_name, sb.bay_type, sb.min_cert_required,
                   sb.max_voltage_rating_v, sb.bay_status,
                   COUNT(wo.workorder_id) FILTER (WHERE wo.work_status NOT IN ('Ready', 'Cancelled')) AS active_wo_count
            FROM service_bay sb
            LEFT JOIN work_order wo ON wo.bay_id = sb.bay_id
            GROUP BY sb.bay_id
            ORDER BY sb.min_cert_required DESC, sb.bay_id ASC
            """
        ).fetchall()

        technicians = c.execute(
            """
            SELECT t.technician_id, t.tech_name, t.cert_level, t.specialization,
                   t.hourly_rate, t.tech_status,
                   COUNT(wo.workorder_id) FILTER (WHERE wo.work_status IN ('Booked', 'Diagnostic', 'Waiting for Parts', 'Repairing', 'QC Testing')) AS active_queue_count,
                   COALESCE(SUM(sp.estimated_labor_hours) FILTER (WHERE wo.work_status IN ('Booked', 'Diagnostic', 'Waiting for Parts', 'Repairing', 'QC Testing')), 0) AS active_queue_hours
            FROM technician t
            LEFT JOIN work_order wo ON wo.technician_id = t.technician_id
            LEFT JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
            GROUP BY t.technician_id
            ORDER BY t.cert_level DESC, t.technician_id ASC
            """
        ).fetchall()

    wo_dicts = [dict(r) for r in work_orders]
    bay_lanes, bay_date_lanes = _attach_gantt_geometry(wo_dicts)
    schedule_dates = sorted({w["schedule_date"] for w in wo_dicts if w["work_status"] != "Cancelled"})

    return (
        True,
        "OK-4.2",
        f"[OK-4.2] Loaded {len(wo_dicts)} work order(s), bay timeline, and technician workload queue.",
        {
            "work_orders": wo_dicts,
            "bays": [dict(r) for r in bays],
            "technicians": [dict(r) for r in technicians],
            "bay_lanes": bay_lanes,
            "bay_date_lanes": bay_date_lanes,
            "schedule_dates": schedule_dates,
        },
    )


def get_work_order_detail(workorder_id: str, conn=None) -> dict | None:
    """Fetch a single Work Order with joined metadata and consumed spare parts."""
    clean_id = (workorder_id or "").strip()
    if not clean_id:
        return None
    with db_connection(current_app.config, conn=conn) as c:
        wo = c.execute(
            """
            SELECT wo.*, v.plate_no, v.vehicle_make, v.vehicle_model, v.vehicle_status,
                   cust.owner_name,
                   sp.package_name, sp.required_cert_level, sp.estimated_labor_hours, sp.base_price,
                   sb.bay_name, sb.min_cert_required,
                   t.tech_name, t.cert_level AS tech_cert_level
            FROM work_order wo
            JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
            JOIN customer cust ON cust.customer_id = v.customer_id
            JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
            JOIN service_bay sb ON sb.bay_id = wo.bay_id
            JOIN technician t ON t.technician_id = wo.technician_id
            WHERE wo.workorder_id = %s
            """,
            (clean_id,),
        ).fetchone()
        if wo is None:
            return None

        used_parts = c.execute(
            """
            SELECT wup.workorder_id, wup.part_id, wup.quantity_used, wup.unit_price_snapshot,
                   (wup.quantity_used * wup.unit_price_snapshot) AS line_total,
                   sp.part_sku, sp.part_name
            FROM workorder_used_part wup
            JOIN spare_part sp ON sp.part_id = wup.part_id
            WHERE wup.workorder_id = %s
            ORDER BY wup.part_id ASC
            """,
            (clean_id,),
        ).fetchall()

        data = dict(wo)
        data["used_parts"] = [dict(r) for r in used_parts]
        return data


def _sync_bay_status(conn, bay_id: str) -> None:
    """Sync SERVICE_BAY.bay_status between Available and Occupied based on active-execution WOs."""
    bay = conn.execute(
        "SELECT bay_status FROM service_bay WHERE bay_id = %s",
        (bay_id,),
    ).fetchone()
    if bay is None or bay["bay_status"] in ("Maintenance", "Offline"):
        return
    in_exec = conn.execute(
        """
        SELECT 1 FROM work_order
        WHERE bay_id = %s
          AND work_status IN ('Diagnostic', 'Waiting for Parts', 'Repairing', 'QC Testing')
        LIMIT 1
        """,
        (bay_id,),
    ).fetchone()
    new_status = "Occupied" if in_exec is not None else "Available"
    if new_status != bay["bay_status"]:
        conn.execute(
            "UPDATE service_bay SET bay_status = %s WHERE bay_id = %s",
            (new_status, bay_id),
        )


def update_work_order_execution(
    workorder_id: str,
    *,
    work_status: str,
    diagnostic_notes: str | None = None,
    qc_result: str = "Pending",
    qc_remarks: str | None = None,
    part_id: str | None = None,
    quantity_used: object = None,
    staff_id: str = "STF-001",
    actor_role: str | None = None,
    actor_technician_id: str | None = None,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 4.3: Progress stage, log notes, atomically deduct consumed parts & record HV QC."""
    clean_id = (workorder_id or "").strip()
    new_status = (work_status or "").strip()
    new_qc = (qc_result or "Pending").strip()
    clean_notes = (diagnostic_notes or "").strip()
    clean_remarks = (qc_remarks or "").strip() or None
    clean_part_id = (part_id or "").strip()

    if too_long(clean_remarks, 255):
        return False, "ERR-4.3", "[ERR-4.3] QC_Remarks cannot exceed 255 characters.", None

    if new_status not in EXECUTION_WORK_STATUSES:
        return (
            False,
            "ERR-4.3",
            f"[ERR-4.3] Invalid Work_Status '{new_status}'.",
            None,
        )
    if new_qc not in VALID_QC_RESULTS:
        return (
            False,
            "ERR-4.3",
            f"[ERR-4.3] Invalid QC_Result '{new_qc}'.",
            None,
        )

    if new_status == "Ready":
        if new_qc != "Passed":
            return (
                False,
                "ERR-4.3",
                "[ERR-4.3] Cannot mark Work Order as Ready unless QC_Result is 'Passed'.",
                None,
            )
        if not clean_notes:
            return (
                False,
                "ERR-4.3",
                "[ERR-4.3] Cannot mark Work Order as Ready unless Diagnostic_Notes is non-empty.",
                None,
            )

    qty_int: int | None = None
    if clean_part_id:
        qty_int = parse_int(quantity_used)
        if qty_int is None or qty_int < 1 or qty_int > 1_000_000:
            return (
                False,
                "ERR-4.3",
                "[ERR-4.3] Quantity_Used must be between 1 and 1,000,000.",
                None,
            )

    with db_connection(current_app.config, conn=conn) as c:
        with c.transaction():
            existing = c.execute(
                """
                SELECT wo.*, sp.required_cert_level
                FROM work_order wo
                JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
                WHERE wo.workorder_id = %s
                FOR UPDATE OF wo
                """,
                (clean_id,),
            ).fetchone()
            if existing is None:
                return False, "ERR-4.3", f"[ERR-4.3] Work Order '{clean_id}' not found.", None
            if actor_role == "Technician":
                if not actor_technician_id or actor_technician_id != existing["technician_id"]:
                    return (
                        False,
                        "ERR-4.3-AUTH",
                        "[ERR-4.3] Access denied: Technicians may only execute Work Orders assigned to them.",
                        None,
                    )
                tech_row = c.execute(
                    "SELECT cert_level FROM technician WHERE technician_id = %s",
                    (actor_technician_id,),
                ).fetchone()
                if tech_row is None or int(tech_row["cert_level"]) < int(existing["required_cert_level"]):
                    return (
                        False,
                        "ERR-4.3-AUTH",
                        "[ERR-4.3] Access denied: Technician certification level is below package requirement.",
                        None,
                    )
            if existing["work_status"] in ("Ready", "Cancelled"):
                return (
                    False,
                    "ERR-4.3",
                    f"[ERR-4.3] Work Order '{clean_id}' is locked because its status is '{existing['work_status']}'.",
                    None,
                )
            if existing["work_status"] != "Booked" and new_status == "Booked":
                return (
                    False,
                    "ERR-4.3",
                    f"[ERR-4.3] Cannot roll back Work Order '{clean_id}' from '{existing['work_status']}' to 'Booked'.",
                    None,
                )
            if existing["work_status"] == "Booked" and new_status == "Ready":
                return (
                    False,
                    "ERR-4.3",
                    f"[ERR-4.3] Cannot mark Booked Work Order '{clean_id}' directly as Ready; progress to Diagnostic/Repairing first.",
                    None,
                )

            deducted_msg = ""
            if clean_part_id and qty_int is not None:
                part = c.execute(
                    "SELECT part_id, part_name, stock_qty, unit_cost, health_status FROM spare_part WHERE part_id = %s FOR UPDATE",
                    (clean_part_id,),
                ).fetchone()
                if part is None:
                    return (
                        False,
                        "ERR-4.3",
                        f"[ERR-4.3] Spare Part '{clean_part_id}' not found.",
                        None,
                    )
                if part["health_status"] in ("Discontinued", "Quarantined"):
                    return (
                        False,
                        "ERR-4.3",
                        f"[ERR-4.3] Spare Part '{clean_part_id}' is {part['health_status']} and cannot be consumed.",
                        None,
                    )
                if qty_int > int(part["stock_qty"]):
                    return (
                        False,
                        "ERR-4.3",
                        (
                            f"[ERR-4.3] Insufficient stock for {clean_part_id} "
                            f"(Requested: {qty_int}, Available: {part['stock_qty']}). "
                            "Set Work_Status to 'Waiting for Parts'."
                        ),
                        None,
                    )

                c.execute(
                    """
                    UPDATE spare_part
                    SET stock_qty = stock_qty - %s,
                        health_status = CASE
                            WHEN stock_qty - %s <= reorder_level AND health_status = 'Serviceable' THEN 'Low_Stock'
                            ELSE health_status
                        END
                    WHERE part_id = %s
                    """,
                    (qty_int, qty_int, clean_part_id),
                )
                existing_used = c.execute(
                    "SELECT quantity_used FROM workorder_used_part WHERE workorder_id = %s AND part_id = %s",
                    (clean_id, clean_part_id),
                ).fetchone()
                if existing_used:
                    c.execute(
                        """
                        UPDATE workorder_used_part
                        SET quantity_used = quantity_used + %s
                        WHERE workorder_id = %s AND part_id = %s
                        """,
                        (qty_int, clean_id, clean_part_id),
                    )
                else:
                    c.execute(
                        """
                        INSERT INTO workorder_used_part (
                            workorder_id, part_id, quantity_used, unit_price_snapshot
                        ) VALUES (%s, %s, %s, %s)
                        """,
                        (clean_id, clean_part_id, qty_int, part["unit_cost"]),
                    )
                deducted_msg = f"; {clean_part_id} stock deducted by {qty_int}"

            if new_status == "Ready":
                c.execute(
                    """
                    UPDATE work_order
                    SET work_status = %s,
                        diagnostic_notes = %s,
                        qc_result = %s,
                        qc_remarks = %s,
                        actual_completion_datetime = COALESCE(actual_completion_datetime, CURRENT_TIMESTAMP)
                    WHERE workorder_id = %s
                    """,
                    (new_status, clean_notes, new_qc, clean_remarks, clean_id),
                )
                other_active = c.execute(
                    """
                    SELECT 1 FROM work_order
                    WHERE vehicle_id = %s
                      AND workorder_id != %s
                      AND work_status NOT IN ('Ready', 'Cancelled')
                    LIMIT 1
                    """,
                    (existing["vehicle_id"], clean_id),
                ).fetchone()
                if other_active is None:
                    c.execute(
                        "UPDATE vehicle SET vehicle_status = 'Active' WHERE vehicle_id = %s",
                        (existing["vehicle_id"],),
                    )
            else:
                c.execute(
                    """
                    UPDATE work_order
                    SET work_status = %s,
                        diagnostic_notes = %s,
                        qc_result = %s,
                        qc_remarks = %s
                    WHERE workorder_id = %s
                    """,
                    (new_status, clean_notes or None, new_qc, clean_remarks, clean_id),
                )

            _sync_bay_status(c, existing["bay_id"])
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M4",
                action_type="UPDATE_WORK_ORDER",
                entity_type="work_order",
                entity_id=clean_id,
                old_value=f"Status={existing['work_status']}, QC={existing['qc_result']}",
                new_value=f"Status={new_status}, QC={new_qc}{deducted_msg}",
                remarks=clean_remarks,
            )

        updated = get_work_order_detail(clean_id, conn=c)
        return (
            True,
            "OK-4.3",
            f"[OK-4.3] {clean_id} updated to '{new_status}' (QC: {new_qc}){deducted_msg}.",
            updated,
        )


def cancel_work_order(
    workorder_id: str,
    *,
    staff_id: str = "STF-001",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 4.4: Cancel an unstarted Booked Work Order with 0 consumed parts."""
    clean_id = (workorder_id or "").strip()
    with db_connection(current_app.config, conn=conn) as c:
        with c.transaction():
            existing = c.execute(
                "SELECT * FROM work_order WHERE workorder_id = %s FOR UPDATE",
                (clean_id,),
            ).fetchone()
            if existing is None:
                return False, "ERR-4.4", f"[ERR-4.4] Work Order '{clean_id}' not found.", None

            if existing["work_status"] != "Booked":
                return (
                    False,
                    "ERR-4.4",
                    f"[ERR-4.4] Cannot cancel Work Order {clean_id} because repair has already started (Status: {existing['work_status']}).",
                    None,
                )

            used_cnt = c.execute(
                "SELECT COUNT(*) AS cnt FROM workorder_used_part WHERE workorder_id = %s",
                (clean_id,),
            ).fetchone()
            if used_cnt and int(used_cnt["cnt"]) > 0:
                return (
                    False,
                    "ERR-4.4",
                    f"[ERR-4.4] Cannot cancel Work Order {clean_id} because spare parts have already been consumed.",
                    None,
                )

            c.execute(
                "UPDATE work_order SET work_status = 'Cancelled' WHERE workorder_id = %s",
                (clean_id,),
            )
            other_active = c.execute(
                """
                SELECT 1 FROM work_order
                WHERE vehicle_id = %s
                  AND workorder_id != %s
                  AND work_status NOT IN ('Ready', 'Cancelled')
                LIMIT 1
                """,
                (existing["vehicle_id"], clean_id),
            ).fetchone()
            if other_active is None:
                c.execute(
                    "UPDATE vehicle SET vehicle_status = 'Active' WHERE vehicle_id = %s",
                    (existing["vehicle_id"],),
                )
            _sync_bay_status(c, existing["bay_id"])
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M4",
                action_type="CANCEL_WORK_ORDER",
                entity_type="work_order",
                entity_id=clean_id,
                old_value="Booked",
                new_value="Cancelled",
                remarks=f"Released {existing['bay_id']} and {existing['technician_id']}",
            )

        return (
            True,
            "OK-4.4",
            f"[OK-4.4] Unstarted appointment {clean_id} cancelled; {existing['bay_id']} slot released.",
            {"workorder_id": clean_id, "bay_id": existing["bay_id"], "vehicle_id": existing["vehicle_id"]},
        )


def list_dispatch_options(conn=None) -> dict:
    """Return dropdown options (vehicles, active packages, bays, technicians) for dispatch & execution."""
    with db_connection(current_app.config, conn=conn) as c:
        vehicles = c.execute(
            """
            SELECT v.vehicle_id, v.plate_no, v.vehicle_make, v.vehicle_model, v.vehicle_status,
                   cust.owner_name
            FROM vehicle v
            JOIN customer cust ON cust.customer_id = v.customer_id
            WHERE v.vehicle_status NOT IN ('Sold', 'Decommissioned')
              AND cust.account_status = 'Active'
            ORDER BY v.vehicle_id ASC
            """
        ).fetchall()
        packages = c.execute(
            """
            SELECT servicepkg_id, package_name, required_cert_level, estimated_labor_hours, package_status
            FROM service_package
            WHERE package_status = 'Active'
            ORDER BY servicepkg_id ASC
            """
        ).fetchall()
        bays = c.execute(
            """
            SELECT bay_id, bay_name, min_cert_required, max_voltage_rating_v, bay_status
            FROM service_bay
            ORDER BY min_cert_required DESC, bay_id ASC
            """
        ).fetchall()
        technicians = c.execute(
            """
            SELECT technician_id, tech_name, cert_level, specialization, tech_status
            FROM technician
            ORDER BY cert_level DESC, technician_id ASC
            """
        ).fetchall()
        spare_parts = c.execute(
            """
            SELECT part_id, part_sku, part_name, stock_qty, unit_cost
            FROM spare_part
            WHERE health_status NOT IN ('Discontinued', 'Quarantined')
            ORDER BY part_id ASC
            """
        ).fetchall()
    return {
        "vehicles": [dict(r) for r in vehicles],
        "packages": [dict(r) for r in packages],
        "bays": [dict(r) for r in bays],
        "technicians": [dict(r) for r in technicians],
        "spare_parts": [dict(r) for r in spare_parts],
    }
