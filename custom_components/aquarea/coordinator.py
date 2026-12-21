"""Coordinator for Aquarea."""

import asyncio
from collections.abc import Callable, Collection
import contextlib
from datetime import date, datetime, time, timedelta
import inspect
import logging

import aioaquarea
from aioaquarea.statistics import DateType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    APP_VERSION_REJECTED,
    CONF_CONSUMPTION_INTERVAL,
    DEFAULT_CONSUMPTION_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MFA_REQUIRED,
    WEEKLY_TIMER_INTERVAL,
    YESTERDAY_REFETCH_HOURS,
)
from .issues import (
    async_clear_agreement_issue,
    async_clear_app_version_issue,
    async_create_agreement_issue,
    async_create_app_version_issue,
)
from .lifetime import (
    LifetimeBlockedError,
    LifetimeStore,
    LifetimeTracker,
    hourly_totals,
    month_totals,
)
from .statistics import CLOUD_TIME_ZONE, cloud_date

_LOGGER = logging.getLogger(__name__)

# aioaquarea-ng 1.4.0 raises AgreementNotAcceptedError (an ApiError with this
# code) when Panasonic's terms or privacy policy changed. Compared by code so
# older library releases still import.
AGREEMENT_NOT_ACCEPTED_CODE = "4103"

# Which optional arguments the installed aioaquarea-ng's
# get_device_consumption_report accepts (see _async_lifetime_sync):
# raise_on_error (failures raise, "no data" is an empty report) and retry_login
# (False: an expired-token error is raised instead of logging in and asking
# again). Older releases have neither.
try:
    _REPORT_PARAMETERS: Collection[str] = inspect.signature(
        aioaquarea.Client.get_device_consumption_report
    ).parameters
except AttributeError, TypeError, ValueError:
    _REPORT_PARAMETERS = ()
LIBRARY_RAISES_ON_ERROR = "raise_on_error" in _REPORT_PARAMETERS
LIBRARY_RETRY_LOGIN = "retry_login" in _REPORT_PARAMETERS

# hass.data[DOMAIN] keys: the lock every history request holds, so that the
# devices of all entries never read their history at the same time, and the
# time until which none may be sent after one device was refused.
LIFETIME_LOCK = "lifetime_history_lock"
LIFETIME_BLOCKED_UNTIL = "lifetime_history_blocked_until"

# When the login itself is refused (an HTTP 403 "request is blocked" page from
# Panasonic's edge security, for example) every poll would start another
# login from the same blocked address, which can keep the block alive. After
# such a failure the next login waits, doubling from the first to the last.
LOGIN_BACKOFF_INITIAL = timedelta(minutes=5)
LOGIN_BACKOFF_MAX = timedelta(minutes=30)


def _is_block(err: BaseException) -> bool:
    """Return whether an error looks like Panasonic refusing us, not a plain failure.

    An HTTP 403 (the library words it "Request rejected with status 403", which
    is what a blocked address gets), 429 and 5xx answers are refusals that
    more requests only prolong, and they are Panasonic-wide: every device and
    account behind this address waits. An ordinary expired token (HTTP 401, or
    the gateway's "Token expires"), an account-specific error such as terms not
    accepted, or a network error concerns this device only and is retried
    after an hour.
    """
    if isinstance(err, aioaquarea.AuthenticationError):
        return "status 403" in str(getattr(err, "error_message", ""))
    if isinstance(err, aioaquarea.ApiError):
        code = str(err.error_code)
        return code == "HTTP_429" or code.startswith("HTTP_5")
    return False


def _weekly_timer_due(
    now: datetime, requested_at: datetime | None, interval: timedelta
) -> bool:
    """Return true if the weekly schedule is due for a read.

    It is due when it was never requested, or the last request is at least
    ``interval`` old. A failed request counts as a request, so a failing read
    is not retried every poll.
    """
    return requested_at is None or now - requested_at >= interval


# The entry's runtime data: one coordinator per device, keyed by device ID.
type AquareaConfigEntry = ConfigEntry[dict[str, AquareaDataUpdateCoordinator]]


class AquareaDataUpdateCoordinator(DataUpdateCoordinator[aioaquarea.Device]):
    """Class to manage fetching Aquarea data."""

    _device: aioaquarea.Device

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: aioaquarea.Client,
        device_info: aioaquarea.data.DeviceInfo,
        lifetime_store: LifetimeStore | None = None,
    ) -> None:
        """Initialize a data updater per Device.

        ``lifetime_store`` is the entry's loaded store of the lifetime totals,
        shared by its devices (see lifetime.py).
        """

        self._client = client
        self._entry = entry
        self._device_info = device_info
        self._device = None

        # Consumption caching / rate limiting
        # Cached consumption results (lists of Consumption objects from aioaquarea.statistics)
        self._month_consumption = None
        self._last_monthly_fetch_time: datetime | None = None
        # When a monthly fetch last brought nothing back, or None.
        self._monthly_failed_at: datetime | None = None
        # The first day of the cloud month the cached list was fetched for,
        # which the month-to-date sensors show (see consumption_month).
        self._consumption_month: date | None = None
        # Hourly consumption (DAY queries) of the last three days, by the
        # cloud's date (UTC, see statistics.CLOUD_TIME_ZONE), with when each day was last asked for and last received. The
        # hourly fetch has its own cadence, independent of the monthly one.
        self._day_consumption: dict[date, list[aioaquarea.Consumption]] = {}
        self._day_requested_at: dict[date, datetime] = {}
        self._day_received_at: dict[date, datetime] = {}
        # Days whose query came back empty, so the warning is logged once.
        self._day_missing: set[date] = set()
        self._hourly_consumption_fetched_at: datetime | None = None

        # Lifetime and today totals, persisted (see lifetime.py), and the
        # background task that reads the history they are built on.
        self.lifetime_store = lifetime_store or LifetimeStore(hass, entry.entry_id)
        self.lifetime: LifetimeTracker = self.lifetime_store.tracker(
            device_info.device_id
        )
        self._lifetime_task: asyncio.Task[None] | None = None
        self._lifetime_listeners: list[Callable[[], None]] = []
        self._lifetime_stopped = False
        self._lifetime_hours_seen: datetime | None = None

        # Weekly schedule: only read while an entity subscribes to it.
        self._weekly_timer: aioaquarea.WeeklyTimer | None = None
        self._weekly_timer_requested_at: datetime | None = None
        self._weekly_timer_fetched_at: datetime | None = None
        self._weekly_timer_subscribers = 0
        self._weekly_timer_failed = False

        # Login back-off: failed logins in a row and when the next may start.
        self._login_failures = 0
        self._login_retry_at: datetime | None = None

        # Main device and zones are fixed at 1 minute
        scan_interval = DEFAULT_SCAN_INTERVAL

        # Monthly consumption is configurable
        self.consumption_interval = entry.options.get(
            CONF_CONSUMPTION_INTERVAL,
            entry.data.get(CONF_CONSUMPTION_INTERVAL, DEFAULT_CONSUMPTION_INTERVAL),
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            # Not the username: the name appears in every log line of the coordinator.
            name=f"{DOMAIN}-{device_info.device_id}",
            update_interval=timedelta(seconds=scan_interval),
        )

    async def async_request_refresh(self, force_fetch: bool = False) -> None:
        """Request a refresh of the data."""
        if force_fetch:
            self._device = None
        await super().async_request_refresh()

    @property
    def device(self) -> aioaquarea.Device:
        """Return the device."""
        return self.data if self.data is not None else self._device

    @property
    def entry(self) -> ConfigEntry:
        """Return the config entry this coordinator belongs to."""
        return self._entry

    @property
    def device_info(self) -> aioaquarea.data.DeviceInfo:
        """Return the device info."""
        return self._device_info

    @property
    def month_consumption(self):
        """Return the last cached month consumption entries or None."""
        return getattr(self, "_month_consumption", None)

    @property
    def consumption_month(self) -> date | None:
        """Return the first day of the cloud month the cached list is for, or None.

        It moves to the next month only once the old month has been fetched
        complete, a few hours into the new one (see _monthly_month_due).
        """
        return self._consumption_month

    def _monthly_month_due(self, now: datetime) -> date | None:
        """Return the first day of the cloud month to fetch now, or None.

        The cloud publishes an hour's consumption about an hour after the
        hour starts, so a month's last hour appears only after the month has
        ended. Requesting the new month at the cloud's midnight lost it. The
        old month therefore stays until it has been fetched at least
        YESTERDAY_REFETCH_HOURS into the new month, as the hourly fetch
        treats yesterday as complete then; that fetch is due at once. The
        new month follows in the next hour, so the recorder files the old
        month's last energy and the new month's first in different hours,
        and the hourly correction can tell them apart (statistics.py).
        After a start, a month younger than YESTERDAY_REFETCH_HOURS waits
        the same way, behind the previous one; an older one is fetched at
        once, without the previous month's final fetch (the polls before
        the start had its last hour by then).

        Within a month the list is refetched every consumption interval, and
        as soon as the cloud's date changes. A fetch that brought nothing
        back is repeated after the interval (at most an hour), not on every
        poll.
        """
        failed_at = self._monthly_failed_at
        if failed_at is not None and now - failed_at < min(
            timedelta(minutes=self.consumption_interval), timedelta(hours=1)
        ):
            return None
        shown = self._consumption_month
        last_fetch = self._last_monthly_fetch_time
        settle = timedelta(hours=YESTERDAY_REFETCH_HOURS)
        if shown is None or last_fetch is None:
            return cloud_date(now - settle).replace(day=1)
        month = cloud_date(now).replace(day=1)
        complete_from = datetime.combine(month, time(), CLOUD_TIME_ZONE) + settle
        if shown < month and now >= complete_from:
            if last_fetch < complete_from:
                return shown
            fetched_hour = last_fetch.astimezone(CLOUD_TIME_ZONE).replace(
                minute=0, second=0, microsecond=0
            )
            if now >= fetched_hour + timedelta(hours=1):
                return month
        if cloud_date(now) != cloud_date(last_fetch) or now - last_fetch >= timedelta(
            minutes=self.consumption_interval
        ):
            return shown
        return None

    @property
    def hourly_consumption_first_day(self) -> date | None:
        """Return the first day with cached hourly consumption, or None."""
        return min(self._day_consumption, default=None)

    @property
    def hourly_consumption(self) -> list[aioaquarea.Consumption]:
        """Return the cached hourly consumption records, oldest first."""
        return [
            record
            for day in sorted(self._day_consumption)
            for record in self._day_consumption[day]
        ]

    @property
    def hourly_consumption_fetched_at(self) -> datetime | None:
        """Return when the hourly consumption was last fetched, or None."""
        return self._hourly_consumption_fetched_at

    @property
    def weekly_timer(self) -> aioaquarea.WeeklyTimer | None:
        """Return the last weekly schedule read, or None."""
        return self._weekly_timer

    @property
    def weekly_timer_fetched_at(self) -> datetime | None:
        """Return when the weekly schedule was last read, or None."""
        return self._weekly_timer_fetched_at

    def subscribe_weekly_timer(self) -> Callable[[], None]:
        """Ask for the weekly schedule to be read; returns the unsubscribe callback."""
        self._weekly_timer_subscribers += 1
        unsubscribed = False

        def _unsubscribe() -> None:
            nonlocal unsubscribed
            if not unsubscribed:
                unsubscribed = True
                self._weekly_timer_subscribers -= 1

        return _unsubscribe

    async def _async_fetch_weekly_timer(self, now: datetime) -> None:
        """Read the weekly schedule if an entity wants it and it is due.

        Every failure is swallowed, authentication errors included: the
        schedule is optional, and the main device fetch handles reauth.
        """
        if self._weekly_timer_subscribers == 0 or not _weekly_timer_due(
            now, self._weekly_timer_requested_at, WEEKLY_TIMER_INTERVAL
        ):
            return
        self._weekly_timer_requested_at = now
        try:
            self._weekly_timer = await self._client.get_weekly_timer(
                self._device.long_id
            )
        except Exception as ex:  # noqa: BLE001 - deliberate: optional data, keep the cached value
            if self._weekly_timer_failed:
                _LOGGER.debug("Failed to fetch the weekly schedule: %s", ex)
            else:
                self._weekly_timer_failed = True
                _LOGGER.warning("Failed to fetch the weekly schedule: %s", ex)
        else:
            self._weekly_timer_failed = False
            self._weekly_timer_fetched_at = now

    def _hourly_days_due(self, now: datetime) -> list[date]:
        """Return the days whose hourly consumption is due for a fetch, oldest first.

        The days are the cloud's (UTC, see statistics.CLOUD_TIME_ZONE). Today
        is fetched every consumption interval. The cloud publishes
        yesterday's last hours after it ends, so yesterday is fetched again,
        at most hourly, until it has been received at least
        YESTERDAY_REFETCH_HOURS into today; after a restart that is the
        first fetch. The day before yesterday is fetched once when missing,
        after a restart: it is the context that lets yesterday be rewritten.
        The intervals run from the last request, so a failing query is
        retried at the same pace rather than on every poll.
        """
        today = cloud_date(now)
        yesterday = today - timedelta(days=1)
        interval = timedelta(minutes=self.consumption_interval)
        complete_from = datetime.combine(today, time(), CLOUD_TIME_ZONE) + timedelta(
            hours=YESTERDAY_REFETCH_HOURS
        )
        days: list[date] = []
        before_yesterday = today - timedelta(days=2)
        requested = self._day_requested_at.get(before_yesterday)
        if before_yesterday not in self._day_received_at and (
            requested is None or now - requested >= interval
        ):
            days.append(before_yesterday)
        received = self._day_received_at.get(yesterday)
        requested = self._day_requested_at.get(yesterday)
        if (received is None or received < complete_from) and (
            requested is None or now - requested >= min(interval, timedelta(hours=1))
        ):
            days.append(yesterday)
        requested = self._day_requested_at.get(today)
        if requested is None or now - requested >= interval:
            days.append(today)
        return days

    async def _async_fetch_hourly_consumption(self, now: datetime) -> None:
        """Fetch the hourly consumption of the days that are due.

        The energy sensors use it to file their hourly statistics under the
        hours the cloud labels the energy with (see statistics.py).
        """
        days = self._hourly_days_due(now)
        if not days:
            return
        fetched = False
        for day in days:
            self._day_requested_at[day] = now
            try:
                records = await self._client.get_device_consumption(
                    self._device.long_id, DateType.DAY, day.strftime("%Y%m%d")
                )
            except aioaquarea.AuthenticationError as ex:
                # As for the month: aioaquarea-ng logs in again on an expired
                # token itself; credential failures go on to start reauth.
                if ex.error_code in (
                    aioaquarea.AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD,
                    aioaquarea.AuthenticationErrorCodes.INVALID_CREDENTIALS,
                    MFA_REQUIRED,
                ):
                    raise
                _LOGGER.warning(
                    "Failed to fetch the hourly consumption of %s: %s", day, ex
                )
                continue
            except Exception as ex:  # noqa: BLE001 - deliberate: warn and keep the cached hourly data
                _LOGGER.warning(
                    "Failed to fetch the hourly consumption of %s: %s", day, ex
                )
                continue
            if records is None:
                # aioaquarea returns None on HTTP and network errors, and
                # when the cloud has no data: a failure, not an empty day.
                # Storing it would wipe the cached hours and revert the
                # corrections built on them. Warn once per day, not at every
                # interval of an outage.
                log = _LOGGER.debug if day in self._day_missing else _LOGGER.warning
                log(
                    "No hourly consumption received for %s; keeping the cached hours",
                    day,
                )
                self._day_missing.add(day)
                continue
            self._day_missing.discard(day)
            self._day_consumption[day] = records
            self._day_received_at[day] = now
            fetched = True
        # Keep the day before yesterday too: it is context for yesterday's
        # first hours, whose energy can be recorded after midnight.
        oldest = cloud_date(now) - timedelta(days=2)
        for cache in (
            self._day_consumption,
            self._day_requested_at,
            self._day_received_at,
        ):
            for day in [day for day in cache if day < oldest]:
                del cache[day]
        self._day_missing = {day for day in self._day_missing if day >= oldest}
        if fetched:
            self._hourly_consumption_fetched_at = now

    async def _async_update_lifetime(self, now: datetime) -> None:
        """Feed the lifetime tracker with this refresh's data; never raises."""
        if self._lifetime_stopped:
            return
        try:
            month = self._consumption_month
            if month is not None and self._month_consumption:
                today = cloud_date(now)
                self.lifetime.observe_month(
                    month, month_totals(self._month_consumption, today), today
                )
            fetched_at = self._hourly_consumption_fetched_at
            if fetched_at is not None and fetched_at != self._lifetime_hours_seen:
                self._lifetime_hours_seen = fetched_at
                self.lifetime.observe_hours(hourly_totals(self.hourly_consumption), now)
            await self.lifetime.async_save_if_needed()
            self._maybe_start_lifetime_sync(now)
        except Exception:
            _LOGGER.exception("Failed to update the lifetime consumption")

    def _maybe_start_lifetime_sync(self, now: datetime) -> None:
        """Start the background sync of the history when it is due.

        Never while a sync runs, the login is backing off after a refusal, or
        the sync's own back-off after a failure has not passed.
        """
        if self._lifetime_stopped:
            return
        if self._lifetime_task is not None and not self._lifetime_task.done():
            return
        if self._login_retry_at is not None and now < self._login_retry_at:
            return
        if not self.lifetime.sync_due(now):
            return
        self._lifetime_task = self._entry.async_create_background_task(
            self.hass,
            self._async_lifetime_sync(),
            name=f"{DOMAIN} lifetime consumption {self._device_info.device_id}",
        )

    async def _async_lifetime_sync(self) -> None:
        """Read the history (backfill, finished months); abort on any failure.

        A failure of any kind ends the run and sets the time of the next
        attempt (hours later, doubling); the progress made is kept. A refusal
        that looks like a block of the address (see ``_is_block``) also makes
        every device wait; any other error waits per device only.
        """

        data = self.hass.data.setdefault(DOMAIN, {})
        lock = data.setdefault(LIFETIME_LOCK, asyncio.Lock())

        def gate() -> None:
            """Refuse a request that would add to a block or has no login."""
            now = dt_util.utcnow()
            blocked_until = data.get(LIFETIME_BLOCKED_UNTIL)
            if blocked_until is not None and now < blocked_until:
                raise LifetimeBlockedError(
                    "Panasonic refused a history request; waiting", access=True
                )
            if not self._client.is_logged:
                raise LifetimeBlockedError("Not logged in")
            if self._login_retry_at is not None and now < self._login_retry_at:
                raise LifetimeBlockedError("The login is backing off")

        async def fetch(end: date) -> aioaquarea.ConsumptionReport | None:
            # With raise_on_error (aioaquarea-ng releases that have it) a
            # failure is an exception and "no data" an empty report; older
            # ones return None for both, which the tracker takes as a failure.
            # retry_login=False keeps the library from logging in and sending
            # the request a second time after a 403.
            kwargs: dict[str, bool] = {}
            if LIBRARY_RAISES_ON_ERROR:
                kwargs["raise_on_error"] = True
            if LIBRARY_RETRY_LOGIN:
                kwargs["retry_login"] = False
            return await self._client.get_device_consumption_report(
                self.device.long_id, DateType.YEAR, end.strftime("%Y%m01"), **kwargs
            )

        try:
            await self.lifetime.async_sync(fetch, lock, gate)
        except Exception as err:  # noqa: BLE001 - deliberate: any failure aborts and retries later
            block = _is_block(err)
            self.lifetime.note_failure(
                dt_util.utcnow(),
                access=block or getattr(err, "access", False),
            )
            retry_at = self.lifetime.retry_at
            if block and retry_at is not None:
                # Every device waits for the same time, not just this one.
                data[LIFETIME_BLOCKED_UNTIL] = max(
                    retry_at, data.get(LIFETIME_BLOCKED_UNTIL) or retry_at
                )
            _LOGGER.warning(
                "Reading the consumption history failed (%s); trying again at %s",
                err,
                f"{dt_util.as_local(retry_at):%H:%M}" if retry_at else "?",
            )
        else:
            self.lifetime.note_success()
        finally:
            self._notify_lifetime_listeners()

    def async_add_lifetime_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Call ``listener`` when the history was read or rebuilt; returns the remover.

        Only the lifetime sensors need it: a coordinator-wide update would
        rewrite the state of every entity at an arbitrary moment.
        """
        self._lifetime_listeners.append(listener)

        def _remove() -> None:
            self._lifetime_listeners.remove(listener)

        return _remove

    def _notify_lifetime_listeners(self) -> None:
        for listener in list(self._lifetime_listeners):
            listener()

    @property
    def lifetime_sync_running(self) -> bool:
        """Return whether the history is being read now."""
        return self._lifetime_task is not None and not self._lifetime_task.done()

    async def async_stop_lifetime_sync(self) -> None:
        """Cancel the history read, wait until it has stopped, and stay stopped.

        A refresh still running during an unload then neither starts another
        read nor schedules a save after the final one.
        """
        self._lifetime_stopped = True
        task = self._lifetime_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def resume_lifetime_sync(self) -> None:
        """Allow the history read again after an unload that did not happen."""
        self._lifetime_stopped = False

    async def async_rebuild_lifetime(self) -> None:
        """Forget the stored history and read it again (the rebuild button)."""
        if self.lifetime_sync_running:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="lifetime_sync_running"
            )
        month = self._consumption_month
        now = dt_util.now()
        today = cloud_date(now)
        totals = (
            month_totals(self._month_consumption, today)
            if month is not None and self._month_consumption
            else None
        )
        await self.lifetime.async_rebuild(month, totals, now, today)
        self._notify_lifetime_listeners()
        self._maybe_start_lifetime_sync(now)

    async def _async_login(self) -> None:
        """Log in, waiting out a back-off after Panasonic refused the login.

        Only an ``API_ERROR`` starts the back-off: wrong credentials, MFA and the
        other typed failures have their own handling, and a network error is
        not a refusal, so none of them delay the next attempt.
        """
        now = dt_util.utcnow()
        if self._login_retry_at is not None and now < self._login_retry_at:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="login_backoff",
                translation_placeholders={
                    "retry_time": f"{dt_util.as_local(self._login_retry_at):%H:%M}"
                },
            )
        try:
            await self._client.login()
        except aioaquarea.AuthenticationError as err:
            if err.error_code == aioaquarea.AuthenticationErrorCodes.API_ERROR:
                self._login_failures += 1
                delay = min(
                    LOGIN_BACKOFF_INITIAL * 2 ** (self._login_failures - 1),
                    LOGIN_BACKOFF_MAX,
                )
                self._login_retry_at = now + delay
                _LOGGER.warning(
                    "Panasonic refused the login (%s); not trying again for %s",
                    err,
                    delay,
                )
            raise
        self._login_failures = 0
        self._login_retry_at = None

    async def _async_update_data(self) -> aioaquarea.Device:
        """Fetch data from Aquarea Smart Cloud Service with tiered intervals."""
        try:
            # Ensure we are logged in and token is valid
            if not self._client.is_logged:
                _LOGGER.debug("Client not logged in or token expired, logging in")
                await self._async_login()

            now = dt_util.now()

            # 1. Fetch Main Device & Zone Details (Every 1 minute - the coordinator's tick)
            # A new device object, with one status request. No consumption
            # interval: the consumption is fetched below, on its own cadence.
            # An expired token is handled by the library (it logs in again, or
            # waits for a just issued one, and repeats the request).
            _LOGGER.debug("Fetching device and zones data from Cloud API (1m interval)")
            self._device = await self._client.get_device(
                device_info=self._device_info,
                timezone=dt_util.get_time_zone(self.hass.config.time_zone),
            )

            # 2. Fetch monthly consumption (used by the month-to-date sensors)
            # The month is the cloud's (UTC, see statistics.cloud_date), and
            # moves on a few hours after the cloud's midnight, once the old
            # month's last hours are in (see _monthly_month_due).
            if (month := self._monthly_month_due(now)) is not None:
                _LOGGER.debug(
                    "Fetching monthly consumption data from Cloud API (%sm interval)",
                    self.consumption_interval,
                )
                month_date_str = month.strftime("%Y%m01")
                try:
                    records = await self._client.get_device_consumption(
                        self._device.long_id, DateType.MONTH, month_date_str
                    )
                    # aioaquarea returns None on HTTP and network errors, and
                    # when the cloud has no data: keep the cached month then.
                    if records is None:
                        self._monthly_failed_at = now
                    else:
                        self._month_consumption = records
                        self._last_monthly_fetch_time = now
                        self._consumption_month = month
                        self._monthly_failed_at = None
                except aioaquarea.AuthenticationError as ex:
                    # Since aioaquarea-ng 1.2.0 auth errors are raised by consumption
                    # calls (they used to return None). Credential failures must not
                    # be hidden behind the cache: let the handler below start reauth.
                    if ex.error_code in (
                        aioaquarea.AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD,
                        aioaquarea.AuthenticationErrorCodes.INVALID_CREDENTIALS,
                        MFA_REQUIRED,
                    ):
                        raise
                    _LOGGER.warning("Failed to fetch month consumption: %s", ex)
                except Exception as ex:  # noqa: BLE001 - deliberate: warn and keep the cached month data
                    _LOGGER.warning("Failed to fetch month consumption: %s", ex)

            # 3. Fetch hourly consumption, on its own cadence
            await self._async_fetch_hourly_consumption(now)

            # 4. Fetch the weekly schedule, only while an entity wants it
            await self._async_fetch_weekly_timer(now)

            # 5. Lifetime and today totals, from the data fetched above
            await self._async_update_lifetime(now)

            # Panasonic accepts the app version again (or still does)
            async_clear_app_version_issue(self.hass, self._entry)
            async_clear_agreement_issue(self.hass, self._entry)
            return self._device  # noqa: TRY300 - the handlers below cover the whole fetch
        except aioaquarea.AuthenticationError as err:
            if err.error_code == APP_VERSION_REJECTED:
                # Not a credentials problem: no reauth, keep polling.
                async_create_app_version_issue(self.hass, self._entry)
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="app_version_rejected"
                ) from err
            if err.error_code in (
                aioaquarea.AuthenticationErrorCodes.INVALID_USERNAME_OR_PASSWORD,
                aioaquarea.AuthenticationErrorCodes.INVALID_CREDENTIALS,
                MFA_REQUIRED,
            ):
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key=(
                        "mfa_required"
                        if err.error_code == MFA_REQUIRED
                        else "invalid_credentials"
                    ),
                ) from err
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="authentication_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except aioaquarea.ClientError as err:
            if getattr(err, "error_code", None) == AGREEMENT_NOT_ACCEPTED_CODE:
                # aioaquarea-ng 1.4.0 AgreementNotAcceptedError: every request
                # fails until the terms are accepted in the Panasonic app.
                async_create_agreement_issue(self.hass, self._entry)
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="agreement_not_accepted"
                ) from err
            # Covers RequestFailedError, non-auth ApiError and InvalidData,
            # which share only this base class. Anything else would reach
            # Home Assistant's generic handler and log a traceback every poll.
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cloud_error",
                translation_placeholders={"error": str(err)},
            ) from err
