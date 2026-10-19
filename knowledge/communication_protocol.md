# Alert Communication Protocol

## Recipients by Level
Applies-to: YELLOW, ORANGE, RED
- YELLOW: shift supervisor, geotechnical engineer
- ORANGE: shift supervisor, geotechnical engineer, mine manager, safety officer
- RED: all of the above plus district disaster management authority and the mines safety regulator

## Message Content
Every alert message must state:
- The alert level and the affected zone
- The key evidence (velocity, acceleration, corroborating instruments, forecast)
- The exposed surface assets and approximate population
- The required immediate actions with the procedure reference
- How to acknowledge the alert

## Acknowledgement and Escalation
Applies-to: ORANGE, RED
- ORANGE and RED alerts must be acknowledged by a control room operator within 30 minutes
- If not acknowledged, escalate to the next tier: mine manager, then the mine owner / agent and regulator
- Use an alternative channel (voice call, radio) if SMS or e-mail delivery fails

## Channel Failure
- If the primary channel fails, retry and then use the fallback channel
- Log every delivery attempt with its outcome for the audit trail
