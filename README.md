# TA-octopusenergy

Octopus Energy add-on for Splunk. A UCC-based add-on that pulls energy data from
the [Octopus Energy Kraken API](https://developer.octopus.energy/) into Splunk
via four modular inputs:

- **agile_rates** — 30-minute Agile tariff unit rates.
- **meter_readings** — half-hourly meter consumption / usage.
- **live_readings** — live (OctoMini / Home Mini) readings.
- **intelligent_octopus** — Intelligent Octopus dispatch/charge slots.

## Compatibility

| Attribute | Value |
|-----------|-------|
| **Add-on version** | 1.0.x |
| **Python runtime** | 3.13 |
| **Supported** | Splunk Enterprise and Cloud 10.4 and later |
| **Tested in CI** | Real-Splunk install/registration harness + AppInspect `cloud`, `future`, `private_victoria` on every push |
| **Deployment roles** | Standalone, Distributed, Search Head Clustering |

The add-on sets `python.required = 3.13`, which every supported Splunk honours,
so it runs on Python 3.13; CI checks that splunkd launched every input on 3.13.
New releases support Splunk 10.4 and later. For an older Splunk, use the last
release that supported it.

## Proxy

Configuration > Proxy sends every request to the Octopus API (all four inputs
and the Meter dropdown on the input form) through an HTTP, SOCKS4 or SOCKS5
proxy. Tick "Remote DNS resolution" to have a SOCKS proxy resolve the API's
host name.

Proxy handling fails closed. The add-on connects directly only when Enable is
unticked (or the Proxy tab has never been saved). When Enable is ticked but the
settings are incomplete or invalid (no host or port, a port outside 1 to 65535,
an unsupported type, a user name without a password or the reverse), or when
the proxy settings cannot be read at all (for example a stored proxy
password that cannot be decrypted), no request is sent at all, not
even a direct one. Each collector logs `Proxy settings unusable: <reason>`
(find it with `index=_internal source=*agile_rates*`, and likewise for the
other input types), and the Meter dropdown shows the same error.

## Testing

CI boots Splunk 10.4 and the newest 10.6 in Docker on every push and runs a pytest suite
that proves the add-on installs and is enabled, all four modular inputs register
and expose their schemes on both (Python 3.13), and no startup
import/init errors appear in `index=_internal`. AppInspect (`cloud`, `future`,
`private_victoria`) runs alongside.

The collectors run end to end against a mock Kraken API (`docker/mock`), through a
real Squid and Dante proxy where the Proxy tab is set, with no real account or
energy data in CI. `tests/upgrade/upgrade_from_release.py` (run separately, last)
installs the latest GitHub release, configures it through its own handlers (an
account, the Proxy tab with a password, an agile and an Intelligent Octopus input),
lets it collect, then installs the build over it and checks that the same inputs
carry on with the stored proxy password, the stored account token and the
release's checkpoint.
