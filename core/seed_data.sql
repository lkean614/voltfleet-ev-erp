-- VoltFleet EV Service Center ERP — Deterministic Seed Dataset
-- Covers all 14 operational tables; staff_user is seeded in core/init_db.py with salted hashes.

-- 1. VENDOR
INSERT INTO vendor (vendor_id, company_name, oem_code, contact_person, phone, email, address, lead_time_days, vendor_status) VALUES
('VND-001', 'CATL High-Voltage Asia Sdn Bhd', 'OEM-CATL-MY', 'Tan Sri Dato'' Lim Wei', '+603-8890-4412', 'orders@catl-asia.com.my', 'Lot 14, Shah Alam Hicom Ind. Park, 40400 Shah Alam', 7, 'Approved'),
('VND-002', 'BYD Battery Components Malaysia Sdn Bhd', 'OEM-BYD-MY', 'Encik Farid Iskandar', '+603-5512-7788', 'supply@byd-components.my', 'No. 88, Persiaran Sabak Bernam, Seksyen 26, Shah Alam', 10, 'Approved'),
('VND-003', 'Unverified Cell Trading Sdn Bhd', 'OEM-UNV-99', 'Mr. Chong Kah Wai', '+603-2201-9900', 'sales@unverified-cell.my', 'Unit 3, Jalan Klang Lama, 58100 Kuala Lumpur', 14, 'Blacklisted');

-- 2. SPARE_PART
INSERT INTO spare_part (part_id, preferred_vendor_id, part_sku, part_name, category, nominal_voltage_v, unit_cost, daily_burn_rate, safety_stock, reorder_level, reorder_qty, stock_qty, bin_location, health_status, last_stocktake_date, stocktake_remarks) VALUES
('PRT-001', 'VND-001', 'SKU-LFP-75KWH-400V', 'LFP Blade Battery Pack 75kWh', 'Battery Pack', 400.00, 18500.00, 2.00, 6, 20, 10, 8, 'HV-ZONE-A-RACK-01', 'Low_Stock', '2026-11-01', 'Verified count matches bin tag'),
('PRT-002', 'VND-002', 'SKU-NMC-100KWH-800V', 'NMC High-Output Pack 100kWh', 'Battery Pack', 800.00, 24000.00, 0.80, 3, 11, 5, 4, 'HV-ZONE-A-RACK-02', 'Low_Stock', '2026-11-01', 'Below ROP threshold; restock pending'),
('PRT-003', 'VND-001', 'SKU-BMS-400V-PRO', 'HV Battery Management Module 400V', 'BMS Module', 400.00, 1850.00, 2.00, 5, 19, 10, 22, 'LV-ZONE-B-BIN-04', 'Serviceable', '2026-11-01', 'Cycle count confirmed'),
('PRT-004', 'VND-002', 'SKU-COOL-GLY-05L', 'Dielectric Thermal Coolant 5L', 'Thermal Coolant', 0.00, 220.00, 1.00, 5, 15, 12, 30, 'CHEM-ZONE-C-SHELF-02', 'Serviceable', '2026-11-01', 'Sealed canisters verified'),
('PRT-005', 'VND-001', 'SKU-CHG-TYPE2-400V', 'Type 2 HV Charging Harness 400V', 'Charging Cable', 400.00, 650.00, 0.50, 3, 7, 6, 12, 'GEN-ZONE-D-BIN-01', 'Serviceable', '2026-11-01', 'Standard stock check OK');

-- 3. PURCHASE_ORDER
INSERT INTO purchase_order (po_id, vendor_id, order_date, expected_delivery_date, received_date, po_status, total_amount, po_remarks) VALUES
('PO-2026-001', 'VND-001', '2026-10-25', '2026-11-01', '2026-11-01', 'Received', 185000.00, 'Initial Q4 LFP 75kWh traction pack replenishment'),
('PO-2026-002', 'VND-001', '2026-11-03', '2026-11-10', NULL, 'Submitted', 185000.00, 'Scheduled replenishment awaiting Shah Alam dock QA');

-- 4. PO_LINE_ITEM
INSERT INTO po_line_item (po_id, part_id, ordered_qty, received_qty, agreed_unit_price, inspection_status, inspection_remarks) VALUES
('PO-2026-001', 'PRT-001', 10, 10, 18500.00, 'Passed', 'All 10 packs passed HV insulation test'),
('PO-2026-002', 'PRT-001', 10, 0, 18500.00, 'Pending', NULL);

-- 5. BATTERY_INVENTORY
INSERT INTO battery_inventory (battery_serial_no, part_id, po_id, nominal_voltage_v, initial_capacity_kwh, current_capacity_kwh, cycle_count, soh_pct, grade_status, pack_status, bin_location, last_tested_date, disposal_remarks, disposed_date) VALUES
('BAT-SN-2026-0891', 'PRT-001', 'PO-2026-001', 400.00, 75.00, 66.00, 420, 88.00, 'Grade A', 'Installed', 'VEH-MOUNT-001', '2026-11-01 09:30:00', NULL, NULL),
('BAT-SN-2026-0892', 'PRT-001', 'PO-2026-001', 400.00, 75.00, 68.00, 310, 90.67, 'Grade A', 'Installed', 'VEH-MOUNT-002', '2026-11-02 11:00:00', NULL, NULL),
('BAT-SN-2026-0893', 'PRT-001', NULL, 400.00, 75.00, 58.00, 890, 77.33, 'Grade B', 'Refurbishing', 'HV-REFURB-RACK-02', '2026-11-02 15:20:00', NULL, NULL),
('BAT-SN-2026-0895', 'PRT-001', 'PO-2026-001', 400.00, 75.00, 72.00, 45, 96.00, 'Grade A', 'In_Stock', 'HV-BUNKER-B01', '2026-11-03 10:15:00', NULL, NULL),
('BAT-SN-2026-0896', 'PRT-001', 'PO-2026-001', 400.00, 75.00, 74.00, 12, 98.67, 'Grade A', 'In_Stock', 'HV-BUNKER-B02', '2026-11-03 10:45:00', NULL, NULL),
('BAT-SN-2026-0899', 'PRT-001', 'PO-2026-001', 400.00, 75.00, 71.00, 60, 94.67, 'Grade A', 'In_Stock', 'HV-BUNKER-B04', '2026-11-03 11:15:00', NULL, NULL);

-- 6. SERVICE_PACKAGE
INSERT INTO service_package (servicepkg_id, package_name, category, hazard_class, required_cert_level, estimated_labor_hours, labor_rate_per_hour, base_price, package_description, package_status) VALUES
('PKG-001', 'Major High-Voltage Pack Dismantle & Swap', 'HV Battery Service', 'Class_3_HV_Live', 3, 4.00, 150.00, 600.00, 'Full HV isolation, pack drop, SoH bench test & module swap', 'Active'),
('PKG-002', 'Thermal Coolant Loop Flush & Seal Check', 'Thermal & Cooling', 'Class_2_Low_Voltage', 2, 3.00, 120.00, 360.00, 'Dielectric coolant purge, pressure test & valve calibration', 'Active'),
('PKG-003', 'Standard EV Preventive Inspection', 'Preventive Maintenance', 'Class_1_Standard', 1, 1.50, 100.00, 150.00, 'Charging port, 12V auxiliary battery & underbody safety check', 'Active'),
('PKG-004', 'Seasonal Charging Port Telemetry Audit', 'Diagnostics', 'Class_1_Standard', 1, 1.00, 100.00, 100.00, 'Off-peak seasonal diagnostic sweep (no active orders)', 'Active');

-- 7. PACKAGE_PART_BOM
INSERT INTO package_part_bom (servicepkg_id, part_id, required_qty, is_mandatory) VALUES
('PKG-001', 'PRT-001', 1, TRUE),
('PKG-002', 'PRT-004', 2, TRUE),
('PKG-003', 'PRT-005', 1, TRUE),
('PKG-004', 'PRT-005', 1, FALSE);

-- 8. SERVICE_BAY
INSERT INTO service_bay (bay_id, bay_name, bay_type, min_cert_required, max_voltage_rating_v, bay_status) VALUES
('BAY-HV-01', 'HV Isolation Lift Bay Alpha', 'HV_Isolation_Bay', 3, 1000.00, 'Occupied'),
('BAY-HV-02', 'HV Isolation Lift Bay Beta', 'HV_Isolation_Bay', 3, 1000.00, 'Available'),
('BAY-LV-01', 'LV Telemetry & Diagnostics Bay', 'LV_Diagnostics', 2, 500.00, 'Available'),
('BAY-GEN-01', 'General Mechanical Bay 1', 'General_Mechanical', 1, 400.00, 'Available');

-- 9. TECHNICIAN
INSERT INTO technician (technician_id, tech_name, phone, email, cert_level, specialization, hourly_rate, tech_status) VALUES
('TECH-001', 'Ir. Ahmad Faiz bin Razak', '+6012-345-6789', 'faiz.razak@voltfleet.com.my', 3, 'HV Battery Pack & BMS Master Tech', 150.00, 'Active'),
('TECH-002', 'Nurul Huda binti Azman', '+6013-554-8821', 'nurul.huda@voltfleet.com.my', 2, 'Thermal Cooling & LV Powertrain Specialist', 120.00, 'Active'),
('TECH-003', 'Suresh Subramaniam', '+6016-778-9012', 'suresh.s@voltfleet.com.my', 1, 'General EV Preventive Maintenance Tech', 100.00, 'Active');

-- 10. CUSTOMER
INSERT INTO customer (customer_id, owner_name, customer_type, phone, email, address, registration_date, account_status) VALUES
('CUST-001', 'GreenLogistics Fleet Sdn Bhd', 'Corporate_Fleet', '+6019-876-5432', 'fleet.ops@greenlogistics.my', 'Level 8, Menara KL Eco City, 59200 Kuala Lumpur', '2021-05-01', 'Active'),
('CUST-002', 'Datuk Seri Khalid bin Omar', 'Individual', '+6012-901-3344', 'khalid.omar@gmail.com', 'No. 18, Jalan Bukit Pantai, Bangsar, 59100 Kuala Lumpur', '2024-03-10', 'Active'),
('CUST-003', 'RapidCharge E-Hailing Sdn Bhd', 'Corporate_Fleet', '+6011-2233-4455', 'dispatch@rapidcharge.my', 'Suite 12, Subang Hi-Tech Park, 47500 Subang Jaya', '2019-02-01', 'Active'),
('CUST-004', 'Mei Ling Tan', 'Individual', '+6017-665-2211', 'meiling.tan@outlook.my', '42, Jalan SS2/64, 47300 Petaling Jaya', '2025-01-05', 'Active');

-- 11. VEHICLE
INSERT INTO vehicle (vehicle_id, customer_id, battery_serial_no, plate_no, vin, vehicle_make, vehicle_model, registration_date, battery_capacity_kwh, current_mileage_km, next_service_date, next_service_mileage_km, preferred_booking_date, vehicle_status) VALUES
('VEH-001', 'CUST-001', 'BAT-SN-2026-0891', 'EV 8899 A', 'LGXCE6CB0P0123456', 'BYD', 'Atto 3 Extended Range', '2021-05-10', 60.48, 112500, '2026-11-15', 120000, '2026-11-15', 'Active'),
('VEH-002', 'CUST-002', 'BAT-SN-2026-0892', 'WYY 7711', 'LRW3E7FA5PC884120', 'Tesla', 'Model Y Long Range', '2024-03-20', 75.00, 42000, '2026-12-20', 55000, '2026-11-15', 'In_Workshop'),
('VEH-003', 'CUST-003', NULL, 'VBD 5522', 'WBA11AW04P0998811', 'BMW', 'iX3 M Sport', '2019-02-15', 74.00, 168000, '2026-10-01', 170000, '2026-11-18', 'In_Workshop'),
('VEH-005', 'CUST-004', NULL, 'EV 5505 E', 'JTDKARFP5K3112233', 'Ora', 'Good Cat 500 Ultra', '2025-01-10', 64.00, 8000, '2027-01-10', 20000, NULL, 'Active');

-- 12. WORK_ORDER
INSERT INTO work_order (workorder_id, vehicle_id, servicepkg_id, bay_id, technician_id, start_datetime, est_completion_datetime, actual_completion_datetime, work_status, diagnostic_notes, qc_result, qc_remarks) VALUES
('WO-2026-0099', 'VEH-003', 'PKG-003', 'BAY-GEN-01', 'TECH-003', '2026-11-01 09:00:00', '2026-11-01 10:30:00', '2026-11-01 10:25:00', 'Ready', 'Routine fleet safety check completed.', 'Passed', 'All mechanical & charging port checks passed'),
('WO-2026-0100', 'VEH-001', 'PKG-001', 'BAY-HV-01', 'TECH-001', '2026-11-03 09:00:00', '2026-11-03 13:30:00', '2026-11-03 13:20:00', 'Ready', 'BMS cell delta > 180mV; pack SoH measured at 66.5%.', 'Passed', 'HV isolation resistance > 500 MOhm verified'),
('WO-2026-0101', 'VEH-001', 'PKG-001', 'BAY-HV-01', 'TECH-001', '2026-11-14 09:00:00', '2026-11-14 14:00:00', '2026-11-14 13:45:00', 'Ready', 'Follow-up HV pack swap & BMS calibration completed.', 'Passed', 'HV isolation resistance > 500 MOhm verified'),
('WO-2026-0102', 'VEH-002', 'PKG-001', 'BAY-HV-01', 'TECH-001', '2026-11-15 09:00:00', '2026-11-15 14:00:00', NULL, 'Repairing', 'Pack drop in progress on HV lift alpha.', 'Pending', NULL),
('WO-2026-0103', 'VEH-003', 'PKG-003', 'BAY-GEN-01', 'TECH-003', '2026-11-18 10:00:00', '2026-11-18 11:30:00', NULL, 'Booked', 'Scheduled preventive maintenance slot.', 'Pending', NULL),
('WO-2026-0104', 'VEH-003', 'PKG-003', 'BAY-GEN-01', 'TECH-003', '2026-11-13 10:00:00', '2026-11-13 11:30:00', '2026-11-13 11:20:00', 'Ready', 'Pre-inspection completed for draft billing.', 'Passed', 'All preventive checks passed');

-- 13. WORKORDER_USED_PART
INSERT INTO workorder_used_part (workorder_id, part_id, quantity_used, unit_price_snapshot) VALUES
('WO-2026-0100', 'PRT-001', 1, 18500.00),
('WO-2026-0101', 'PRT-001', 1, 18500.00);

-- 14. INVOICE_WARRANTY
INSERT INTO invoice_warranty (invoice_id, workorder_id, replacement_battery_sn, invoice_date, claim_mileage_km, tested_soh_pct, warranty_coverage_type, warranty_claim_status, prorated_copay_pct, parts_subtotal, labor_subtotal, discount_amount, warranty_deduction_amt, co_pay_amount, grand_total, amount_paid, payment_status, oem_feedback_remarks) VALUES
('INV-2026-0501', 'WO-2026-0100', 'BAT-SN-2026-0891', '2026-11-03 15:00:00', 112500, 66.50, 'Prorated_CoPay', 'Pending_OEM', 70.31, 18500.00, 600.00, 0.00, 5492.65, 13007.35, 13607.35, 0.00, 'Unpaid', 'Submitted to BYD OEM portal; awaiting approval'),
('INV-2026-0502', 'WO-2026-0099', NULL, '2026-11-01 11:00:00', 168000, NULL, 'Not_Applicable', 'No_Claim', 100.00, 0.00, 150.00, 0.00, 0.00, 0.00, 150.00, 150.00, 'Settled', NULL),
('INV-2026-0504', 'WO-2026-0104', NULL, '2026-11-13 12:00:00', 168000, NULL, 'Not_Applicable', 'No_Claim', 100.00, 0.00, 150.00, 0.00, 0.00, 0.00, 150.00, 0.00, 'Draft', NULL);
