# Instrument Fault and Data-Quality Procedure

## Spikes and Outliers
Applies-to: MAINT, YELLOW
An instrument producing isolated spikes is treated as SUSPECT, not as ground movement.
- Exclude spike readings from velocity calculations and keep them for review
- Raise a maintenance ticket for the instrumentation technician
- Inspect cabling, power supply, data logger and mounting of the instrument
- Compare with neighbouring instruments before drawing any geotechnical conclusion

## Instrument Not Reporting
Applies-to: MAINT
An instrument that stops reporting creates a blind spot in the monitoring network.
- Raise a maintenance ticket within one hour of the instrument going stale
- Check gateway connectivity, logger battery and telemetry link
- If the instrument covers an ORANGE or RED zone, deploy manual survey readings (total station / levelling) until restored
- Record the outage period in the monitoring register

## Degraded Coverage
Applies-to: MAINT, YELLOW, ORANGE, RED
- When fewer than half of the instruments in a zone are healthy, treat the zone risk as uncertain
- Increase manual inspections and do not lower the alert level until coverage is restored
