# Orbit conventions and external checks

Run `uv run sim audit` inside sim to reproduce the residuals. These tests cover different models. Each number describes agreement with the named dataset only.

## Space Race catalog

[Earth shells](reference/earth_shells.json) preserves six sets of elements and states at ticks 0, 753 and 1083 from the [catalog](https://space-race.durableintel.com/v1/catalog). For these nodes, positions behave as Sun-relative kilometres and velocities as Earth-relative km/s in the server's Y-up axes. Never difference those positions to validate the raw velocity without removing Earth's motion first.

The previous Earth primary period of about 8766.19988 hours introduced a common offset of 15,877.47 km at tick 753. The simulator uses **8766.0 hours**, inferred at the earlier epoch and checked again at 1083. For local motion use each published period to advance mean anomaly, then use the gravitational parameter to set velocity magnitude. With the existing period-based derivative this requires multiplying by the published period divided by the two-body period. This correction is scoped to `sim shell`. The shared transfer planner is unchanged.

The maximum residual across the 18 states is 0.000221 m in position and 2.76 × 10⁻⁸ m/s in velocity, rounded up. This verifies the observed convention only at the captured epochs. The 6778 km semimajor axis of leo_return corresponds to 407 km above the game's 6371 km sphere. A 400 km circular target has radius 6771 km.

## Physical coasting and verification

The [propagator](src/simtwin/orbit.py) embeds the launch plane using site latitude and azimuth. Restore inertial arc by adding projected rotation times flight duration to downrange and dividing by radius. Set initial inertial pad longitude to zero by convention. No absolute epoch, RAAN alignment with a catalog node or Earth-fixed ground track follows from this convention.

The elliptic solution uses Lagrange f and g with a safeguarded Newton iteration. The optional Cartesian RK4 mode adds the [J2 perturbation](https://docs.poliastro.space/en/stable/autoapi/poliastro/core/perturbations/index.html) with [J2 = 0.00108262668](https://ai-solutions.com/_freeflyeruniversityguide/j2_perturbation.htm), [equatorial radius 6378137 m](https://earth-info.nga.mil/?action=wgs84&dir=wgs84) and steps up to 5 s. Positions in metres and velocities in m/s use a geocentric inertial frame with north along z. The output time is elapsed seconds after cutoff. Both coast models omit drag, third bodies, radiation, terrain and orientation corrections and cannot predict orbital lifetime.

The [NASA NESC case 02](https://nescacademy.nasa.gov/flightsim/2015/orbital/occ02) analytical file gives 481 rows over eight hours. Starting from row zero, the maximum vector errors are 0.000839 m and 7.83 × 10⁻⁷ m/s for a fitted μ of 398600436000000 m³/s². Using the game's 398600441800000 instead gives 6.243 m and 0.007204 m/s. The fitted constant is a diagnostic specific to this file. The tests also compare the polar RK4 coast against the 3D solution and check fourth-order convergence of the Cartesian kernel.

[Archive metadata](reference/independent/archives.json) records the NASA files and hashes. The [atmospheric case 17](https://nescacademy.nasa.gov/flightsim/2015/atmospheric/acc17) samples in source units and [other orbit cases](https://nescacademy.nasa.gov/flightsim/2015) 03A, 06B and 07C are future comparison material. Their vehicle, atmosphere or gravity differ from the game. [Horizons](https://ssd-api.jpl.nasa.gov/doc/horizons.html) samples are geometric DE441 Earth-centred vectors for the Moon and Sun, ICRF frame, km and km/s, Julian dates TDB. They are independent references and do not drive game motion.
