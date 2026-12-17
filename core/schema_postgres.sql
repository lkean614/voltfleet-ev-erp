-- VoltFleet EV Service Center ERP — 16-Table 3NF PostgreSQL Schema
-- Aligned with SPEC.md Section 9.2 and ADRs 0001 & 0002

DROP TABLE IF EXISTS audit_log CASCADE;
DROP TABLE IF EXISTS staff_user CASCADE;
DROP TABLE IF EXISTS invoice_warranty CASCADE;
DROP TABLE IF EXISTS workorder_used_part CASCADE;
DROP TABLE IF EXISTS work_order CASCADE;
DROP TABLE IF EXISTS vehicle CASCADE;
DROP TABLE IF EXISTS customer CASCADE;
DROP TABLE IF EXISTS technician CASCADE;
DROP TABLE IF EXISTS service_bay CASCADE;
DROP TABLE IF EXISTS package_part_bom CASCADE;
DROP TABLE IF EXISTS service_package CASCADE;
DROP TABLE IF EXISTS battery_inventory CASCADE;
DROP TABLE IF EXISTS po_line_item CASCADE;
DROP TABLE IF EXISTS purchase_order CASCADE;
DROP TABLE IF EXISTS spare_part CASCADE;
DROP TABLE IF EXISTS vendor CASCADE;

-- Table 1: VENDOR
CREATE TABLE vendor (
    vendor_id       VARCHAR(10)  PRIMARY KEY,
    company_name    VARCHAR(100) NOT NULL UNIQUE,
    oem_code        VARCHAR(30)  NOT NULL UNIQUE,
    contact_person  VARCHAR(80)  NOT NULL,
    phone           VARCHAR(20)  NOT NULL,
    email           VARCHAR(100) NOT NULL UNIQUE,
    address         VARCHAR(255) NOT NULL,
    lead_time_days  INT          NOT NULL CHECK (lead_time_days >= 1),
    vendor_status   VARCHAR(20)  NOT NULL DEFAULT 'Approved'
                    CHECK (vendor_status IN ('Approved', 'Blacklisted', 'Inactive'))
);

-- Table 2: SPARE_PART
CREATE TABLE spare_part (
    part_id             VARCHAR(10)   PRIMARY KEY,
    preferred_vendor_id VARCHAR(10)   NOT NULL REFERENCES vendor(vendor_id),
    part_sku            VARCHAR(40)   NOT NULL UNIQUE,
    part_name           VARCHAR(120)  NOT NULL,
    category            VARCHAR(40)   NOT NULL
                        CHECK (category IN ('Battery Pack', 'Inverter', 'BMS Module', 'Charging Cable', 'Thermal Coolant')),
    nominal_voltage_v   DECIMAL(7,2)  NOT NULL CHECK (nominal_voltage_v >= 0),
    unit_cost           DECIMAL(10,2) NOT NULL CHECK (unit_cost > 0),
    daily_burn_rate     DECIMAL(8,2)  NOT NULL DEFAULT 0.50 CHECK (daily_burn_rate >= 0),
    safety_stock        INT           NOT NULL CHECK (safety_stock >= 0),
    reorder_level       INT           NOT NULL CHECK (reorder_level >= 0),
    reorder_qty         INT           NOT NULL CHECK (reorder_qty >= 1),
    stock_qty           INT           NOT NULL CHECK (stock_qty >= 0),
    bin_location        VARCHAR(30)   NOT NULL,
    health_status       VARCHAR(25)   NOT NULL DEFAULT 'Serviceable'
                        CHECK (health_status IN ('Serviceable', 'Low_Stock', 'Quarantined', 'Discontinued')),
    last_stocktake_date DATE          NULL,
    stocktake_remarks   VARCHAR(255)  NULL
);

-- Table 3: PURCHASE_ORDER
CREATE TABLE purchase_order (
    po_id                  VARCHAR(15)   PRIMARY KEY,
    vendor_id              VARCHAR(10)   NOT NULL REFERENCES vendor(vendor_id),
    order_date             DATE          NOT NULL DEFAULT CURRENT_DATE,
    expected_delivery_date DATE          NOT NULL,
    received_date          DATE          NULL,
    po_status              VARCHAR(20)   NOT NULL DEFAULT 'Draft'
                           CHECK (po_status IN ('Draft', 'Submitted', 'Received', 'Cancelled')),
    total_amount           DECIMAL(12,2) NOT NULL DEFAULT 0.00 CHECK (total_amount >= 0),
    po_remarks             VARCHAR(255)  NULL,
    CHECK (expected_delivery_date >= order_date)
);

-- Table 4: PO_LINE_ITEM (3NF Composite Key #1)
CREATE TABLE po_line_item (
    po_id              VARCHAR(15)   NOT NULL REFERENCES purchase_order(po_id) ON DELETE CASCADE,
    part_id            VARCHAR(10)   NOT NULL REFERENCES spare_part(part_id),
    ordered_qty        INT           NOT NULL CHECK (ordered_qty >= 1),
    received_qty       INT           NOT NULL DEFAULT 0,
    agreed_unit_price  DECIMAL(10,2) NOT NULL CHECK (agreed_unit_price > 0),
    inspection_status  VARCHAR(20)   NOT NULL DEFAULT 'Pending'
                       CHECK (inspection_status IN ('Pending', 'Passed', 'Partial_Reject', 'Failed')),
    inspection_remarks VARCHAR(255)  NULL,
    PRIMARY KEY (po_id, part_id),
    CHECK (received_qty >= 0 AND received_qty <= ordered_qty)
);

-- Table 5: BATTERY_INVENTORY
CREATE TABLE battery_inventory (
    battery_serial_no    VARCHAR(20)  PRIMARY KEY,
    part_id              VARCHAR(10)  NOT NULL REFERENCES spare_part(part_id),
    po_id                VARCHAR(15)  NULL REFERENCES purchase_order(po_id),
    nominal_voltage_v    DECIMAL(7,2) NOT NULL CHECK (nominal_voltage_v > 0),
    initial_capacity_kwh DECIMAL(6,2) NOT NULL CHECK (initial_capacity_kwh > 0),
    current_capacity_kwh DECIMAL(6,2) NOT NULL CHECK (current_capacity_kwh > 0 AND current_capacity_kwh <= initial_capacity_kwh),
    cycle_count          INT          NOT NULL DEFAULT 0 CHECK (cycle_count >= 0),
    soh_pct              DECIMAL(5,2) NOT NULL CHECK (soh_pct >= 0 AND soh_pct <= 100),
    grade_status         VARCHAR(15)  NOT NULL CHECK (grade_status IN ('Grade A', 'Grade B', 'Grade C')),
    pack_status          VARCHAR(20)  NOT NULL DEFAULT 'In_Stock'
                         CHECK (pack_status IN ('In_Stock', 'Allocated', 'Installed', 'Refurbishing', 'Scrapped')),
    bin_location         VARCHAR(30)  NOT NULL,
    last_tested_date     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    disposal_remarks     VARCHAR(255) NULL,
    disposed_date        DATE         NULL
);

-- Table 6: SERVICE_PACKAGE
CREATE TABLE service_package (
    servicepkg_id         VARCHAR(10)   PRIMARY KEY,
    package_name          VARCHAR(100)  NOT NULL UNIQUE,
    category              VARCHAR(40)   NOT NULL
                          CHECK (category IN ('Preventive Maintenance', 'HV Battery Service', 'Powertrain & Inverter', 'Thermal & Cooling', 'Diagnostics')),
    hazard_class          VARCHAR(30)   NOT NULL
                          CHECK (hazard_class IN ('Class_1_Standard', 'Class_2_Low_Voltage', 'Class_3_HV_Live')),
    required_cert_level   INT           NOT NULL CHECK (required_cert_level IN (1, 2, 3)),
    estimated_labor_hours DECIMAL(5,2)  NOT NULL CHECK (estimated_labor_hours >= 0.5),
    labor_rate_per_hour   DECIMAL(8,2)  NOT NULL CHECK (labor_rate_per_hour > 0),
    base_price            DECIMAL(10,2) NOT NULL CHECK (base_price >= 0),
    package_description   VARCHAR(255)  NOT NULL,
    package_status        VARCHAR(20)   NOT NULL DEFAULT 'Active'
                          CHECK (package_status IN ('Active', 'Archived', 'Discontinued'))
);

-- Table 7: PACKAGE_PART_BOM (3NF Composite Key #2)
CREATE TABLE package_part_bom (
    servicepkg_id VARCHAR(10) NOT NULL REFERENCES service_package(servicepkg_id) ON DELETE CASCADE,
    part_id       VARCHAR(10) NOT NULL REFERENCES spare_part(part_id),
    required_qty  INT         NOT NULL CHECK (required_qty >= 1),
    is_mandatory  BOOLEAN     NOT NULL DEFAULT TRUE,
    PRIMARY KEY (servicepkg_id, part_id)
);

-- Table 8: SERVICE_BAY
CREATE TABLE service_bay (
    bay_id               VARCHAR(10)  PRIMARY KEY,
    bay_name             VARCHAR(60)  NOT NULL UNIQUE,
    bay_type             VARCHAR(30)  NOT NULL
                         CHECK (bay_type IN ('General_Mechanical', 'LV_Diagnostics', 'HV_Isolation_Bay')),
    min_cert_required    INT          NOT NULL CHECK (min_cert_required IN (1, 2, 3)),
    max_voltage_rating_v DECIMAL(7,2) NOT NULL DEFAULT 1000.00,
    bay_status           VARCHAR(20)  NOT NULL DEFAULT 'Available'
                         CHECK (bay_status IN ('Available', 'Occupied', 'Maintenance', 'Offline'))
);

-- Table 9: TECHNICIAN
CREATE TABLE technician (
    technician_id  VARCHAR(10)  PRIMARY KEY,
    tech_name      VARCHAR(80)  NOT NULL,
    phone          VARCHAR(20)  NOT NULL UNIQUE,
    email          VARCHAR(100) NOT NULL UNIQUE,
    cert_level     INT          NOT NULL CHECK (cert_level IN (1, 2, 3)),
    specialization VARCHAR(60)  NOT NULL,
    hourly_rate    DECIMAL(8,2) NOT NULL CHECK (hourly_rate > 0),
    tech_status    VARCHAR(20)  NOT NULL DEFAULT 'Active'
                   CHECK (tech_status IN ('Active', 'On_Leave', 'Inactive'))
);

-- Table 10: CUSTOMER
CREATE TABLE customer (
    customer_id       VARCHAR(10)  PRIMARY KEY,
    owner_name        VARCHAR(100) NOT NULL,
    customer_type     VARCHAR(20)  NOT NULL DEFAULT 'Individual'
                      CHECK (customer_type IN ('Individual', 'Corporate_Fleet')),
    phone             VARCHAR(20)  NOT NULL,
    email             VARCHAR(100) NOT NULL UNIQUE,
    address           VARCHAR(255) NOT NULL,
    registration_date DATE         NOT NULL DEFAULT CURRENT_DATE,
    account_status    VARCHAR(20)  NOT NULL DEFAULT 'Active'
                      CHECK (account_status IN ('Active', 'Inactive', 'Suspended'))
);

-- Table 11: VEHICLE
CREATE TABLE vehicle (
    vehicle_id              VARCHAR(10)  PRIMARY KEY,
    customer_id             VARCHAR(10)  NOT NULL REFERENCES customer(customer_id),
    battery_serial_no       VARCHAR(20)  NULL UNIQUE REFERENCES battery_inventory(battery_serial_no),
    plate_no                VARCHAR(15)  NOT NULL UNIQUE,
    vin                     VARCHAR(17)  NOT NULL UNIQUE CHECK (LENGTH(vin) = 17),
    vehicle_make            VARCHAR(40)  NOT NULL,
    vehicle_model           VARCHAR(60)  NOT NULL,
    registration_date       DATE         NOT NULL,
    battery_capacity_kwh    DECIMAL(6,2) NOT NULL CHECK (battery_capacity_kwh > 0),
    current_mileage_km      INT          NOT NULL CHECK (current_mileage_km >= 0),
    next_service_date       DATE         NOT NULL,
    next_service_mileage_km INT          NOT NULL CHECK (next_service_mileage_km >= 0),
    preferred_booking_date  DATE         NULL,
    vehicle_status          VARCHAR(20)  NOT NULL DEFAULT 'Active'
                            CHECK (vehicle_status IN ('Active', 'In_Workshop', 'Sold', 'Decommissioned'))
);

-- Table 12: WORK_ORDER
CREATE TABLE work_order (
    workorder_id               VARCHAR(15)  PRIMARY KEY,
    vehicle_id                 VARCHAR(10)  NOT NULL REFERENCES vehicle(vehicle_id),
    servicepkg_id              VARCHAR(10)  NOT NULL REFERENCES service_package(servicepkg_id),
    bay_id                     VARCHAR(10)  NOT NULL REFERENCES service_bay(bay_id),
    technician_id              VARCHAR(10)  NOT NULL REFERENCES technician(technician_id),
    start_datetime             TIMESTAMP    NOT NULL,
    est_completion_datetime    TIMESTAMP    NOT NULL,
    actual_completion_datetime TIMESTAMP    NULL,
    work_status                VARCHAR(25)  NOT NULL DEFAULT 'Booked'
                               CHECK (work_status IN ('Booked', 'Diagnostic', 'Waiting for Parts', 'Repairing', 'QC Testing', 'Ready', 'Cancelled')),
    diagnostic_notes           TEXT         NULL,
    qc_result                  VARCHAR(15)  NOT NULL DEFAULT 'Pending'
                               CHECK (qc_result IN ('Pending', 'Passed', 'Failed')),
    qc_remarks                 VARCHAR(255) NULL,
    CHECK (est_completion_datetime > start_datetime)
);

-- Table 13: WORKORDER_USED_PART (3NF Composite Key #3)
CREATE TABLE workorder_used_part (
    workorder_id        VARCHAR(15)   NOT NULL REFERENCES work_order(workorder_id) ON DELETE CASCADE,
    part_id             VARCHAR(10)   NOT NULL REFERENCES spare_part(part_id),
    quantity_used       INT           NOT NULL CHECK (quantity_used >= 1),
    unit_price_snapshot DECIMAL(10,2) NOT NULL CHECK (unit_price_snapshot > 0),
    PRIMARY KEY (workorder_id, part_id)
);

-- Table 14: INVOICE_WARRANTY
CREATE TABLE invoice_warranty (
    invoice_id             VARCHAR(15)   PRIMARY KEY,
    workorder_id           VARCHAR(15)   NOT NULL REFERENCES work_order(workorder_id),
    replacement_battery_sn VARCHAR(20)   NULL REFERENCES battery_inventory(battery_serial_no),
    invoice_date           TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    claim_mileage_km       INT           NOT NULL CHECK (claim_mileage_km >= 0),
    tested_soh_pct         DECIMAL(5,2)  NULL CHECK (tested_soh_pct >= 0 AND tested_soh_pct <= 100),
    warranty_coverage_type VARCHAR(25)   NOT NULL DEFAULT 'Not_Applicable'
                           CHECK (warranty_coverage_type IN ('Not_Applicable', 'Fully_Covered', 'Prorated_CoPay', 'Out_Of_Warranty')),
    warranty_claim_status  VARCHAR(25)   NOT NULL DEFAULT 'No_Claim'
                           CHECK (warranty_claim_status IN ('No_Claim', 'Pending_OEM', 'Warranty_Approved', 'Warranty_Rejected')),
    prorated_copay_pct     DECIMAL(5,2)  NOT NULL DEFAULT 100.00 CHECK (prorated_copay_pct >= 0 AND prorated_copay_pct <= 100),
    parts_subtotal         DECIMAL(12,2) NOT NULL CHECK (parts_subtotal >= 0),
    labor_subtotal         DECIMAL(10,2) NOT NULL CHECK (labor_subtotal >= 0),
    discount_amount        DECIMAL(10,2) NOT NULL DEFAULT 0.00 CHECK (discount_amount >= 0),
    warranty_deduction_amt DECIMAL(12,2) NOT NULL DEFAULT 0.00 CHECK (warranty_deduction_amt >= 0),
    co_pay_amount          DECIMAL(12,2) NOT NULL DEFAULT 0.00 CHECK (co_pay_amount >= 0),
    grand_total            DECIMAL(12,2) NOT NULL CHECK (grand_total >= 0),
    amount_paid            DECIMAL(12,2) NOT NULL DEFAULT 0.00 CHECK (amount_paid >= 0 AND amount_paid <= grand_total),
    payment_status         VARCHAR(20)   NOT NULL DEFAULT 'Draft'
                           CHECK (payment_status IN ('Draft', 'Unpaid', 'Partially_Paid', 'Settled', 'Voided')),
    oem_feedback_remarks   VARCHAR(255)  NULL
);

CREATE UNIQUE INDEX uq_active_wo_invoice
    ON invoice_warranty (workorder_id)
    WHERE payment_status <> 'Voided';

-- Table 15: STAFF_USER
CREATE TABLE staff_user (
    staff_id       VARCHAR(15)  PRIMARY KEY,
    full_name      VARCHAR(100) NOT NULL,
    email          VARCHAR(100) NOT NULL UNIQUE,
    password_hash  VARCHAR(255) NOT NULL,
    role           VARCHAR(30)  NOT NULL
                   CHECK (role IN ('Admin', 'Procurement_Officer', 'Workshop_Manager', 'Technician', 'Billing_Officer')),
    technician_id  VARCHAR(10)  NULL UNIQUE REFERENCES technician(technician_id),
    account_status VARCHAR(20)  NOT NULL DEFAULT 'Active'
                   CHECK (account_status IN ('Active', 'Inactive')),
    created_at     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Table 16: AUDIT_LOG
CREATE TABLE audit_log (
    audit_id    BIGSERIAL    PRIMARY KEY,
    staff_id    VARCHAR(15)  NOT NULL REFERENCES staff_user(staff_id),
    module_code VARCHAR(20)  NOT NULL,
    action_type VARCHAR(40)  NOT NULL,
    entity_type VARCHAR(40)  NOT NULL,
    entity_id   VARCHAR(30)  NOT NULL,
    old_value   TEXT         NULL,
    new_value   TEXT         NULL,
    remarks     VARCHAR(255) NULL,
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
