"""The PostHog project key telemetry sends with.

Empty in the repository, so a source or editable install sends nothing. The
release workflow writes the public ``phc_`` key from the ``POSTHOG_KEY``
repository variable here before it builds the wheel.
"""

POSTHOG_KEY = ""
