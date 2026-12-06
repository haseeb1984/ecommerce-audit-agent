-- Hostinger MySQL: enforce one batch_number per license.
-- The prior three-column index included created_at, so it did not prevent two
-- batches for the same license from reusing a sequence number.
--
-- Review collisions before applying:
-- SELECT license_key, batch_number, COUNT(*) AS duplicate_count,
--        GROUP_CONCAT(id ORDER BY created_at, id) AS batch_ids
-- FROM scan_batches
-- GROUP BY license_key, batch_number
-- HAVING COUNT(*) > 1;
--
-- Create the stronger index BEFORE dropping the legacy index. If historical
-- duplicates exist, MySQL rejects this CREATE and leaves the old guard intact.
-- Reconcile those rows explicitly, then rerun this migration.
SET @scan_batch_license_sequence_index_exists = (
    SELECT COUNT(*)
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'scan_batches'
      AND index_name = 'uq_scan_batches_license_batch_number'
);
SET @scan_batch_license_sequence_index_sql = IF(
    @scan_batch_license_sequence_index_exists = 0,
    'CREATE UNIQUE INDEX uq_scan_batches_license_batch_number ON scan_batches (license_key, batch_number)',
    'SELECT 1'
);
PREPARE scan_batch_license_sequence_index_stmt FROM @scan_batch_license_sequence_index_sql;
EXECUTE scan_batch_license_sequence_index_stmt;
DEALLOCATE PREPARE scan_batch_license_sequence_index_stmt;

-- Remove the obsolete, weaker index only after the new unique index exists.
SET @scan_batch_old_sequence_index_exists = (
    SELECT COUNT(*)
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'scan_batches'
      AND index_name = 'uq_scan_batches_sequence'
);
SET @scan_batch_old_sequence_index_sql = IF(
    @scan_batch_old_sequence_index_exists > 0,
    'DROP INDEX uq_scan_batches_sequence ON scan_batches',
    'SELECT 1'
);
PREPARE scan_batch_old_sequence_index_stmt FROM @scan_batch_old_sequence_index_sql;
EXECUTE scan_batch_old_sequence_index_stmt;
DEALLOCATE PREPARE scan_batch_old_sequence_index_stmt;
