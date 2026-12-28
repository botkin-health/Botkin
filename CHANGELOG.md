# Changelog

Notable changes to Botkin. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/). Until 1.0.0 the API and the database schema may change between versions.

## [Unreleased]

### Added
- "Growth" page in the admin panel: new users, activation and retention by week.
- `docker compose` setup with a configurable port, checked from a clean clone.
- English README, contribution guide, security policy, code of conduct, issue and pull request templates.
- One shared check for impossible blood pressure values across every import path.

### Changed
- Cardiovascular risk is calculated only when smoking status is known.
- Glucose time-in-range is weighted by time, not by the number of readings.
- Adaptive energy expenditure uses only the days between the first and last weigh-in.
- Settings saved from the mini app no longer overwrite fields that were not sent.

### Fixed
- Portions such as "ate half" were applied twice in some food messages.
- A button under an older meal card could save a different meal.
- Lab results in mg/dL are converted instead of being read as mmol/L.
- Food suggestions respect the allergies in the profile.
- `/health_token revoke` revokes the key.
- Body weight in pounds from Apple Health is converted to kilograms.
- Dates near New Year resolve to the right year.
- Backups are verified before old copies are rotated out.

### Security
- Health values are no longer written to server logs.
- WHOOP tokens are stored on the persistent data volume.

## [0.6.0]

See the [commits between 0.5.0 and 0.6.0](https://github.com/botkin-health/Botkin/compare/v0.5.0...v0.6.0).

## [0.5.0] - 2026-05-12

- Automatic webhook registration, semantic versioning.

## [0.4.0] - 2026-05-12

- HealthVault renamed to Botkin.

[Unreleased]: https://github.com/botkin-health/Botkin/compare/v0.6.0...dev
[0.6.0]: https://github.com/botkin-health/Botkin/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/botkin-health/Botkin/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/botkin-health/Botkin/releases/tag/v0.4.0
