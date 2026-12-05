# Check decision-email replies on request

When Derek asks for a reply check, an online leader named in
`[decision_email].gmail_leaders` can call `decision_mail_check_replies_now()`.
The leader needs an active grant for the current registration. Wait for the
normal relay wake and claim before opening Gmail. The request returns a
task ID and the number of eligible decisions, or `nothing_to_check`.

A second request returns a check that still has eligible targets or an active claim.
An unclaimed check with no eligible targets can be replaced by a new one.
Only a newly queued on-demand check counts toward the five-minute limit.
A rate-limited response includes `next_allowed_at` as a Unix timestamp.
On-demand checks leave the scheduled interval unchanged.
