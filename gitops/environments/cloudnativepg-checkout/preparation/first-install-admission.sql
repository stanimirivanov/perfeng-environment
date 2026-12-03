BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT perfeng_preparation.admit_first_install() AS checked \gset
COMMIT;
