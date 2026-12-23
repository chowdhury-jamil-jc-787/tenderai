# WA and Tamworth on the main worker

With DAILY_COLLECTION=true the main worker checks the Dhaka 14:00 daily gate, database leases, service settings and the current source retry times. It starts with TenderLink Tamworth and then Tenders WA when both are due. The jobs are sequential. The daily batch can start later if the worker is busy or a provider delay is active. There is no Windows dependency, mailbox, daily file task or extra cron entry. The SA adapter and supplier settings are unchanged.

The normal WA browser reader follows the live public New This Week menu and uses the weekly result and public detail pages. It skips the optional date search form which has rejected requests. Dates can come from saved evidence, public details or a verified intersection of weekly release ranges. If no date is verified, the notice can still be found under All dates. A weekly listing cannot establish complete historical coverage. Existing approved feeds and the explicit HTTP reader retain their configuration.

Tamworth waits for the full advertised count of references and closing times. Empty or incomplete challenges are not successful zero-count feeds. A valid list can contain zero electrical matches. Both jobs retain the existing electrical scope, storage and after-fetch location workflow.

A blocked landing page or listing is a failed run. An unavailable WA detail can leave the valid weekly listing usable. The worker does not change identities, replay challenges, switch sources after denial or clear retry delays. If the VPS is refused, obtain provider approval or a compatible authorised feed. Do not set a feed URL to the normal login or listing page.

After deployment run the installer with --status. Confirm the worker is healthy and both sources show a scheduled run under vps_daily_1. The last successful totals are historical when the latest attempt failed. An empty list of open tenders does not establish whether a portal request succeeded. The server keeps job history in /api/jobs and source summaries in /api/sources.
