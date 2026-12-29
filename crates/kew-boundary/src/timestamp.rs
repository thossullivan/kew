//! Zero-dependency RFC 3339 UTC timestamp normalizer matching Python's
//! `dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")`.

/// Parse an RFC 3339 / ISO 8601 timezone-aware timestamp and format it as
/// `%Y-%m-%dT%H:%M:%S.%fZ` (UTC with 6 microsecond digits).
///
/// Rejects naive timestamps (missing `Z` or `±HH:MM` offset).
pub fn normalize_utc_micros(raw: &str) -> Result<String, String> {
    let (total_secs, micros) = parse_timestamp(raw.trim(), false)?;
    let utc_days = total_secs.div_euclid(86_400);
    let secs_of_day = total_secs.rem_euclid(86_400) as u32;
    let (uy, um, ud) = civil_from_days(utc_days);
    let uh = secs_of_day / 3_600;
    let umin = (secs_of_day % 3_600) / 60;
    let usec = secs_of_day % 60;

    Ok(format!(
        "{uy:04}-{um:02}-{ud:02}T{uh:02}:{umin:02}:{usec:02}.{micros:06}Z"
    ))
}

/// Parse the feed's strict RFC 3339 profile to UTC microseconds since the epoch.
pub fn parse_rfc3339_micros(raw: &str) -> Result<i64, String> {
    let (seconds, micros) = parse_timestamp(raw, true)?;
    Ok(seconds * 1_000_000 + i64::from(micros))
}

pub(crate) fn parse_iso_date(s: &str) -> Result<i64, String> {
    if !s.is_ascii() || s.len() != 10 || s.as_bytes()[4] != b'-' || s.as_bytes()[7] != b'-' {
        return Err("invalid calendar date".into());
    }
    let year = parse_u32(&s[0..4])? as i32;
    let month = parse_u32(&s[5..7])?;
    let day = parse_u32(&s[8..10])?;
    if !(1..=9999).contains(&year) || day == 0 || day > days_in_month(year, month) {
        return Err("calendar date out of range".into());
    }
    Ok(days_from_civil(year, month, day))
}

fn parse_timestamp(s: &str, strict: bool) -> Result<(i64, u32), String> {
    let bytes = s.as_bytes();
    if !s.is_ascii() || bytes.len() < 20 {
        return Err("invalid timestamp".into());
    }
    if bytes[10] != b'T' && (strict || !matches!(bytes[10], b't' | b' ')) {
        return Err("invalid date-time separator".into());
    }
    if bytes[13] != b':' || bytes[16] != b':' {
        return Err("invalid time separator".into());
    }

    let days = parse_iso_date(&s[..10])?;
    let hour: u32 = parse_u32(&s[11..13])?;
    let minute: u32 = parse_u32(&s[14..16])?;
    let second: u32 = parse_u32(&s[17..19])?;

    if hour > 23 || minute > 59 || second > 59 {
        return Err("time out of range".into());
    }

    let rest = &s[19..];
    let (micros, tz_part) = if let Some(after_dot) = rest.strip_prefix('.') {
        let frac_len = after_dot.bytes().take_while(|b| b.is_ascii_digit()).count();
        if frac_len == 0 {
            return Err("empty fractional seconds".into());
        }
        let frac = &after_dot[..frac_len];
        let micros = parse_micros(if strict {
            &frac[..frac_len.min(6)]
        } else {
            frac
        })?;
        (micros, &after_dot[frac_len..])
    } else {
        (0u32, rest)
    };

    if strict && tz_part != "Z" && tz_part.len() != 6 {
        return Err("expected Z or ±HH:MM".into());
    }
    let offset_seconds = parse_tz_offset(tz_part)?;
    let total_secs =
        days * 86_400 + i64::from(hour) * 3_600 + i64::from(minute) * 60 + i64::from(second)
            - i64::from(offset_seconds);

    let (uy, _, _) = civil_from_days(total_secs.div_euclid(86_400));
    if !(1..=9999).contains(&uy) {
        return Err("UTC year out of range".into());
    }
    Ok((total_secs, micros))
}

fn parse_u32(slice: &str) -> Result<u32, String> {
    if !slice.bytes().all(|b| b.is_ascii_digit()) {
        return Err(format!("expected digits, got {slice:?}"));
    }
    slice.parse::<u32>().map_err(|e| e.to_string())
}

fn parse_micros(frac: &str) -> Result<u32, String> {
    if frac.len() > 6 {
        return Err("fractional seconds exceed microsecond precision".into());
    }
    let mut padded = [b'0'; 6];
    padded[..frac.len()].copy_from_slice(frac.as_bytes());
    let text = std::str::from_utf8(&padded).map_err(|e| e.to_string())?;
    text.parse::<u32>().map_err(|e| e.to_string())
}

fn parse_tz_offset(tz: &str) -> Result<i32, String> {
    if tz == "Z" || tz == "z" {
        return Ok(0);
    }
    let bytes = tz.as_bytes();
    if bytes.is_empty() {
        return Err("created_at_utc must be timezone-aware (UTC)".into());
    }
    let sign = match bytes[0] {
        b'+' => 1,
        b'-' => -1,
        _ => return Err(format!("invalid timezone offset {tz:?}")),
    };
    let rest = &tz[1..];
    let (oh, om, os) = match rest.len() {
        5 if rest.as_bytes()[2] == b':' => (parse_u32(&rest[0..2])?, parse_u32(&rest[3..5])?, 0),
        4 => (parse_u32(&rest[0..2])?, parse_u32(&rest[2..4])?, 0),
        8 if rest.as_bytes()[2] == b':' && rest.as_bytes()[5] == b':' => (
            parse_u32(&rest[0..2])?,
            parse_u32(&rest[3..5])?,
            parse_u32(&rest[6..8])?,
        ),
        _ => return Err(format!("invalid timezone offset {tz:?}")),
    };
    if oh > 23 || om > 59 || os > 59 {
        return Err("timezone offset out of range".into());
    }
    Ok(sign * (oh as i32 * 3600 + om as i32 * 60 + os as i32))
}

fn is_leap(year: i32) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

fn days_in_month(year: i32, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

/// Howard Hinnant's civil-to-days algorithm (days since 1970-01-01).
fn days_from_civil(year: i32, month: u32, day: u32) -> i64 {
    let y = i64::from(year) - if month <= 2 { 1 } else { 0 };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400) as u64;
    let m = u64::from(month);
    let d = u64::from(day);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i64 - 719_468
}

/// Howard Hinnant's days-to-civil algorithm (inverse of `days_from_civil`).
pub(crate) fn civil_from_days(z: i64) -> (i32, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    (year as i32, m as u32, d as u32)
}

#[cfg(kani)]
mod proofs {
    use super::*;

    fn two_digits(field: &mut [u8], value: u8) {
        field[0] = b'0' + value / 10;
        field[1] = b'0' + value % 10;
    }

    #[kani::proof]
    #[kani::unwind(28)]
    fn rejects_truncated_and_out_of_range_times() {
        let mut raw = *b"1970-01-01T00:00:00+00:00";
        let length = usize::from(kani::any::<u8>()) % raw.len();
        let truncated = std::str::from_utf8(&raw[..length]).unwrap();
        assert!(parse_rfc3339_micros(truncated).is_err());

        let (start, limit) = match kani::any::<u8>() % 5 {
            0 => (11, 24),
            1 => (14, 60),
            2 => (17, 60),
            3 => (20, 24),
            _ => (23, 60),
        };
        let invalid = limit + kani::any::<u8>() % (100 - limit);
        two_digits(&mut raw[start..], invalid);
        assert!(parse_rfc3339_micros(std::str::from_utf8(&raw).unwrap()).is_err());
    }

    #[kani::proof]
    #[kani::unwind(24)]
    fn preserves_epoch_order() {
        let mut before = *b"1969-12-31T23:59:00Z";
        let mut after = *b"1970-01-01T00:00:00Z";
        let a = kani::any::<u8>() % 60;
        let b = kani::any::<u8>() % 60;
        two_digits(&mut before[17..], a);
        two_digits(&mut after[17..], b);
        let first = parse_rfc3339_micros(std::str::from_utf8(&before).unwrap()).unwrap();
        let second = parse_rfc3339_micros(std::str::from_utf8(&after).unwrap()).unwrap();
        assert_eq!(first, (i64::from(a) - 60) * 1_000_000);
        assert_eq!(second, i64::from(b) * 1_000_000);
        assert!(first < second);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_z_and_offsets_to_utc_microseconds() {
        assert_eq!(
            normalize_utc_micros("2026-12-22T12:00:00Z").unwrap(),
            "2026-12-22T12:00:00.000000Z"
        );
        assert_eq!(
            normalize_utc_micros("2026-12-22T23:30:15.12-02:00").unwrap(),
            "2026-12-23T01:30:15.120000Z"
        );
        assert_eq!(
            normalize_utc_micros("2024-03-01T00:30:00+02:00").unwrap(),
            "2024-02-29T22:30:00.000000Z"
        );
    }

    #[test]
    fn rejects_naive_timestamps() {
        assert!(normalize_utc_micros("2026-12-22T12:00:00").is_err());
    }
}
