from datetime import timedelta

import pytz
from pytz import utc

from odoo import api, fields, models
from odoo.tools.translate import _ as _t
from odoo.exceptions import ValidationError


def _hours_to_hhmm(decimal_hours):
    """Convert decimal hours (e.g. 8.5) to 'HH:MM' string."""
    h = int(decimal_hours)
    m = round((decimal_hours - h) * 60)
    return f"{h:02d}:{m:02d}"


class HrAttendance(models.Model):
    _inherit = 'hr.attendance'

    # ── Punishment Hours field ───────────────────────────────────────────────

    punishment_hours = fields.Float(
        string='Punishment Hours',
        readonly=True,
        default=0.0,
        help=(
            'Punishment hours applied to this attendance record when the employee '
            'checked out after the Post Check-Out Tolerance window. '
            'Set automatically — do not edit manually.'
        ),
    )

    # ── Internal helpers ─────────────────────────────────────────────────────

    def _get_shift_tz(self, resource_calendar, company):
        """
        Odoo stores resource.calendar hour_from/hour_to in the calendar's
        own 'tz' field. This is the ONLY correct timezone to use.
        If somehow empty, fall back to company timezone via res.lang.
        """
        # Primary: calendar's own tz (this is where hour_from/hour_to are defined)
        cal_tz = resource_calendar.tz  # always present on resource.calendar in Odoo
        if cal_tz:
            try:
                return pytz.timezone(cal_tz)
            except pytz.UnknownTimeZoneError:
                pass

        # Fallback: company's timezone from ir.config_parameter or lang
        try:
            tz_str = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
            # Actually use company partner tz
            tz_str = company.partner_id.tz
            if tz_str:
                return pytz.timezone(tz_str)
        except Exception:
            pass

        return utc

    def _get_shift_bounds(self, dt_local, resource_calendar):
        """
        Return (hour_from, hour_to) decimal for the weekday of dt_local.
        dayofweek '0'=Mon...'6'=Sun matches Python weekday().
        Returns (None, None) if no lines for that day.
        """
        dow = str(dt_local.weekday())
        lines = resource_calendar.attendance_ids.filtered(
            lambda a: a.dayofweek == dow
        )
        if not lines:
            return None, None
        return min(lines.mapped('hour_from')), max(lines.mapped('hour_to'))

    def _to_utc_naive(self, local_tz_aware):
        """Convert tz-aware local datetime to naive UTC."""
        return local_tz_aware.astimezone(utc).replace(tzinfo=None)

    def _shift_bound_as_utc(self, check_in_utc_naive, shift_tz, decimal_hour):
        """
        Build the UTC naive datetime for a shift boundary hour on the same
        LOCAL date as check_in.

        Steps:
          1. Convert check_in UTC → local date in shift_tz
          2. Build local datetime at decimal_hour on that date
          3. Convert back to UTC naive

        This correctly handles UTC+N timezones where local date != UTC date.
        """
        # Step 1: find the local date
        check_in_local = utc.localize(check_in_utc_naive).astimezone(shift_tz)

        # Step 2: build shift boundary in local time
        h = int(decimal_hour)
        m = round((decimal_hour % 1) * 60)
        shift_local = check_in_local.replace(
            hour=h, minute=m, second=0, microsecond=0
        )

        # Step 3: back to UTC naive
        return shift_local.astimezone(utc).replace(tzinfo=None)

    # ── 1. Pre Check-In Tolerance ────────────────────────────────────────────

    @api.constrains('check_in', 'employee_id')
    def _check_pre_checkin_tolerance(self):
        """
        Block check-in ONLY if strictly BEFORE (shift_start - tolerance).

        Example: shift 08:00 Asia/Dhaka (UTC+6), tolerance 2 hrs
          shift_start UTC = 02:00
          earliest UTC    = 00:00
          check_in 07:30 local = 01:30 UTC → 01:30 < 00:00 = False → ✅ allowed
          check_in 05:30 local = 23:30 UTC (prev day) → blocked ❌
        """
        for record in self:
            if not record.check_in or not record.employee_id:
                continue

            company = record.employee_id.company_id or self.env.company
            tolerance_hours = company.attendance_pre_checkin_tolerance
            if not tolerance_hours:
                continue

            employee = record.employee_id
            resource_calendar = (
                employee.resource_calendar_id or company.resource_calendar_id
            )
            if not resource_calendar:
                continue

            shift_tz = self._get_shift_tz(resource_calendar, company)

            # Detect weekday in local timezone
            check_in_local = utc.localize(record.check_in).astimezone(shift_tz)
            shift_start_hour, _ = self._get_shift_bounds(
                check_in_local, resource_calendar
            )
            if shift_start_hour is None:
                continue

            # All boundary math in UTC naive
            shift_start_utc = self._shift_bound_as_utc(
                record.check_in, shift_tz, shift_start_hour
            )
            earliest_utc = shift_start_utc - timedelta(hours=tolerance_hours)

            if record.check_in < earliest_utc:
                earliest_local = utc.localize(earliest_utc).astimezone(shift_tz)
                raise ValidationError(_t(
                    "⛔ Early check-in not allowed!\n\n"
                    "Employee         : %(employee)s\n"
                    "Shift starts at  : %(shift)s\n"
                    "Tolerance        : %(tol).2f hour(s)\n"
                    "Earliest allowed : %(earliest)s\n"
                    "Attempted        : %(actual)s\n\n"
                    "Please check in at or after %(earliest)s.",
                    employee=employee.name,
                    shift=_hours_to_hhmm(shift_start_hour),
                    tol=tolerance_hours,
                    earliest=earliest_local.strftime('%H:%M'),
                    actual=check_in_local.strftime('%H:%M'),
                ))

    # ── 2. Post Check-Out Tolerance + Punishment ─────────────────────────────

    @api.constrains('check_out', 'check_in', 'employee_id')
    def _check_post_checkout_tolerance(self):
        """
        Block / punish check-out ONLY if strictly AFTER (shift_end + tolerance).

        Example: shift ends 18:00 Asia/Dhaka (UTC+6), tolerance 2 hrs
          shift_end UTC  = 12:00
          latest UTC     = 14:00
          check_out 19:59 local = 13:59 UTC → allowed ✅
          check_out 20:01 local = 14:01 UTC → punishment/block ❌

        punishment_hours > 0:
          check_out = check_in  (so worked_hours = 0)
          punishment_hours stored on record

        punishment_hours = 0:
          ValidationError
        """
        for record in self:
            if not record.check_out or not record.check_in or not record.employee_id:
                continue

            company = record.employee_id.company_id or self.env.company
            post_tol = company.attendance_post_checkout_tolerance
            if not post_tol:
                continue

            punishment_hours = company.attendance_checkout_punishment_hours

            employee = record.employee_id
            resource_calendar = (
                employee.resource_calendar_id or company.resource_calendar_id
            )
            if not resource_calendar:
                continue

            shift_tz = self._get_shift_tz(resource_calendar, company)
            check_in_local = utc.localize(record.check_in).astimezone(shift_tz)

            _, shift_end_hour = self._get_shift_bounds(
                check_in_local, resource_calendar
            )
            if shift_end_hour is None:
                continue

            shift_end_utc = self._shift_bound_as_utc(
                record.check_in, shift_tz, shift_end_hour
            )
            latest_utc = shift_end_utc + timedelta(hours=post_tol)

            if record.check_out > latest_utc:
                if punishment_hours:
                    # check_out = check_in → worked_hours = 0
                    self.env.cr.execute(
                        """UPDATE hr_attendance
                              SET check_out        = check_in,
                                  punishment_hours = %s
                            WHERE id = %s""",
                        (punishment_hours, record.id),
                    )
                    record.invalidate_recordset()
                    return

                else:
                    latest_local = utc.localize(latest_utc).astimezone(shift_tz)
                    actual_local = utc.localize(record.check_out).astimezone(shift_tz)
                    raise ValidationError(_t(
                        "⛔ Late check-out not allowed!\n\n"
                        "Employee              : %(employee)s\n"
                        "Shift ends at         : %(shift_end)s\n"
                        "Post Check-Out Tol.   : %(tol).2f hour(s)\n"
                        "Latest allowed        : %(latest)s\n"
                        "Attempted             : %(actual)s\n\n"
                        "Check-out after %(latest)s is not permitted.",
                        employee=employee.name,
                        shift_end=_hours_to_hhmm(shift_end_hour),
                        tol=post_tol,
                        latest=latest_local.strftime('%H:%M'),
                        actual=actual_local.strftime('%H:%M'),
                    ))

    # ── 3. Punishment via Odoo's auto-checkout cron ──────────────────────────

    def _apply_checkout_punishment(self):
        """
        Apply punishment to records just auto-checked-out by Odoo's cron.
        check_out = check_in so worked_hours = 0.
        """
        for record in self:
            if not record.check_in or not record.check_out:
                continue
            company = record.employee_id.company_id or self.env.company
            punishment_hours = company.attendance_checkout_punishment_hours
            if not punishment_hours:
                continue
            self.env.cr.execute(
                """UPDATE hr_attendance
                      SET check_out        = check_in,
                          punishment_hours = %s
                    WHERE id = %s""",
                (punishment_hours, record.id),
            )
            record.invalidate_recordset()

    def _cron_auto_check_out(self):
        """Extend Odoo 19's cron to apply punishment hours after auto-checkout."""
        open_before = self.search([('check_out', '=', False)])
        result = super()._cron_auto_check_out()
        auto_checked_out = open_before.filtered(lambda a: a.check_out)
        if auto_checked_out:
            auto_checked_out._apply_checkout_punishment()
        return result
