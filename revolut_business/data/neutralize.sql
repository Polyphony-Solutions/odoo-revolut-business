-- Remove saved credentials and their expiry dates in every company.
DELETE FROM ir_config_parameter
 WHERE key ~ '^revolut_business[.]connection[.][0-9]+[.](feed|treasury|draft|payment|webhook)(_expires)?$';

-- An unfinished setup wizard can also contain an encrypted credential.
UPDATE revolut_connect SET sealed = NULL WHERE sealed IS NOT NULL;
