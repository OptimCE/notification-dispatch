# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The emails carry OptimCE's logo and green (`#2e7d32`); they used a teal found
  nowhere else in the product. The logo is `<APP_URL>/email/logo.png`, served by
  crm-frontend: **deploy the frontend that has it first**. Keycloak's own emails
  now share this layout (optimce-keycloak-theme).

### Fixed

- The pull of Brevo's blocked-contact list works again after its first pass. Every
  later one sent `startDate` without `endDate`, which Brevo refuses (400
  `missing_parameter`): bounces, complaints and unsubscribes that came in after the
  worker started were never recorded. The first pass after a start reads the whole
  list, so deploying this catches up on its own.
- A pass that fails no longer moves the cursor forward. The next one reads the
  whole list again instead of skipping what was missed.
- `unsubscribedViaMA` and `unsubscribedViaEmail` are recorded as unsubscribes; they
  were stored as hard bounces, the reason shown in a user's data export.
- Brevo's `invalid_parameter` no longer puts the recipient on the suppression list.
  The code also covers a bad sender or replyTo, so a configuration mistake could
  block valid addresses for good. The message itself still fails permanently.

Rows already written wrong are repaired by
`crm-backend/database_script/2026-12-16_email_suppression_repair.sql` (migrator:
`optimce-crm` 24). **Run it before this image starts**: it unblocks every address
blocked at send time, and the first pass puts back the ones Brevo really blocks.

### Added

- Initial release. Polls `outbound_message` in the CRM database and delivers
  queued email: reap, claim (`FOR UPDATE SKIP LOCKED`), suppression filter,
  render, send, settle.
- `EmailTransport` Protocol with `SMTP` (aiosmtplib), `BREVO`
  (`POST /v3/smtp/email`) and `NOOP` adapters, selected by `EMAIL_TRANSPORT`
  through a factory. `NOOP` is refused outside local/test.
- Jinja2 email templates for six notification types across four locales, plus a
  `_default` set so an unrecognised type degrades instead of dead-lettering.
- Periodic pull of Brevo's blocked-contact list into `email_suppression`. Brevo
  reports bounces by webhook only and this service has no inbound HTTP surface,
  so the sync runs outbound instead.

### Notes

- This service owns no tables. The delivery schema lives in
  `crm-backend/database_script/2026-08-03_notification_delivery.sql`, so that a
  producer's enqueue rides on its own transaction.
- First production consumer of `aiosmtplib`, which four other services have
  declared and never imported. First production HTTP client (`httpx`) in the
  Python services.
