import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { fetchFastingCalendar, type FastingCalendar as CalendarData } from "./api";

const DAY_MS = 24 * 60 * 60 * 1000;

function dayDate(value: string) {
  return new Date(`${value}T00:00:00Z`);
}

function dateLabel(value: string) {
  return dayDate(value).toLocaleDateString(undefined, {
    timeZone: "UTC", weekday: "long", day: "numeric", month: "long", year: "numeric",
  });
}

function duration(seconds: number) {
  const minutes = Math.floor(seconds / 60);
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function level(seconds: number | undefined) {
  if (seconds === undefined) return 0;
  if (seconds < 6 * 3600) return 1;
  if (seconds < 12 * 3600) return 2;
  if (seconds < 18 * 3600) return 3;
  return 4;
}

function CalendarGrid({ calendar }: { calendar: CalendarData }) {
  const [selectedDate, setSelectedDate] = useState(calendar.through_date);
  const scrollRef = useRef<HTMLDivElement>(null);
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  const dates = useMemo(() => {
    const first = dayDate(calendar.first_date).getTime();
    const last = dayDate(calendar.through_date).getTime();
    const items: string[] = [];
    for (let time = first; time <= last; time += DAY_MS) {
      items.push(new Date(time).toISOString().slice(0, 10));
    }
    return items;
  }, [calendar.first_date, calendar.through_date]);
  const recorded = useMemo(
    () => new Map(calendar.days.map((day) => [day.date, day])),
    [calendar.days],
  );
  const selectedIndex = Math.max(0, dates.indexOf(selectedDate));
  const selected = dates[selectedIndex];
  const leading = (dayDate(calendar.first_date).getUTCDay() + 6) % 7;
  const columns = Math.ceil((leading + dates.length) / 7);
  const markers = dates.flatMap((day, index) => {
    const date = dayDate(day);
    if (index !== 0 && date.getUTCDate() !== 1) return [];
    return [{ column: Math.floor((leading + index) / 7), date }];
  }).filter((marker, index, all) =>
    index === all.length - 1 || all[index + 1].column !== marker.column,
  );

  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollLeft = scrollRef.current.scrollWidth;
  }, [calendar.first_date, calendar.through_date]);

  function move(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const direction: Record<string, number> = {
      ArrowLeft: -7, ArrowRight: 7, ArrowUp: -1, ArrowDown: 1,
    };
    const offset = direction[event.key];
    if (offset === undefined) return;
    event.preventDefault();
    const next = Math.max(0, Math.min(dates.length - 1, index + offset));
    setSelectedDate(dates[next]);
    buttons.current[next]?.focus();
  }

  if (!selected) return <p role="alert">Could not load fasting calendar dates.</p>;
  const selectedFast = recorded.get(selected);

  return (
    <>
      <p className="hint">
        Longest completed fast ending each day, in {calendar.timezone}. Active fasts are not included.
        {!calendar.timezone_configured && " Set your timezone with /timezone in the chat."}
      </p>
      <p className="hint">Select a day for details. Use arrow keys to move through the calendar.</p>
      <div className="fast-calendar-scroll" ref={scrollRef}>
        <div className="fast-calendar-layout">
          <div
            className="fast-calendar-months"
            style={{ gridTemplateColumns: `repeat(${columns}, var(--calendar-cell))` }}
            aria-hidden="true"
          >
            {markers.map((marker, index) => (
              <span
                key={`${marker.date.getUTCFullYear()}-${marker.date.getUTCMonth()}`}
                style={{ gridColumn: `${marker.column + 1} / ${markers[index + 1]?.column !== undefined ? markers[index + 1].column + 1 : columns + 1}` }}
              >
                {marker.date.toLocaleDateString(undefined, { timeZone: "UTC", month: "short" })}
              </span>
            ))}
          </div>
          <div className="fast-calendar-body">
            <div className="fast-calendar-weekdays" aria-hidden="true">
              <span>Mon</span><span /><span>Wed</span><span /><span>Fri</span><span /><span />
            </div>
            <div className="fast-calendar-grid" role="group" aria-label="Completed fasts by day">
              {Array.from({ length: leading }, (_, index) => <span key={`empty-${index}`} />)}
              {dates.map((day, index) => {
                const item = recorded.get(day);
                const description = item
                  ? `${item.fast_count} completed fast${item.fast_count === 1 ? "" : "s"}, longest ${duration(item.longest_seconds)}`
                  : "no completed fasts";
                return (
                  <button
                    key={day}
                    ref={(button) => { buttons.current[index] = button; }}
                    className={`fast-calendar-cell fast-level-${level(item?.longest_seconds)}`}
                    aria-label={`${dateLabel(day)}: ${description}`}
                    aria-pressed={day === selected}
                    tabIndex={day === selected ? 0 : -1}
                    onClick={() => setSelectedDate(day)}
                    onFocus={() => setSelectedDate(day)}
                    onKeyDown={(event) => move(event, index)}
                  />
                );
              })}
            </div>
          </div>
        </div>
      </div>
      <div className="fast-calendar-legend" aria-label="Duration color scale">
        {[
          ["No completed fast", 0], ["Under 6h", 1], ["6–<12h", 2],
          ["12–<18h", 3], ["18h or more", 4],
        ].map(([label, index]) => (
          <span key={index}><i className={`fast-calendar-swatch fast-level-${index}`} aria-hidden="true" />{label}</span>
        ))}
      </div>
      <div className="chart-detail" aria-live="polite">
        <h3>{dateLabel(selected)}</h3>
        {selectedFast ? (
          <p>
            {selectedFast.fast_count} completed fast{selectedFast.fast_count === 1 ? "" : "s"} ·{" "}
            longest {duration(selectedFast.longest_seconds)}
          </p>
        ) : <p>No completed fasts on this day.</p>}
      </div>
      {calendar.invalid_fasts > 0 && (
        <p className="hint" role="status">
          {calendar.invalid_fasts} fast{calendar.invalid_fasts === 1 ? " has" : "s have"} invalid times and could not be shown. Correct them in the chat with /fasts.
        </p>
      )}
      <p className="hint">Color shows duration, not a health assessment.</p>
    </>
  );
}

export function FastingCalendar() {
  const [calendar, setCalendar] = useState<CalendarData>();
  const [error, setError] = useState<string>();
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setCalendar(undefined);
    setError(undefined);
    fetchFastingCalendar(controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setCalendar(result);
      },
      (reason: Error) => {
        if (!controller.signal.aborted) setError(reason.message);
      },
    );
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") setRefresh((value) => value + 1);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  return (
    <section className="card" aria-labelledby="fast-calendar-heading">
      <h2 id="fast-calendar-heading" className="card-heading">Fasting calendar</h2>
      <p className="hint">Past 6 calendar months through today.</p>
      {error && (
        <div role="alert">
          <p>{error}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </div>
      )}
      {!calendar && !error && <p className="hint">Loading calendar…</p>}
      {calendar && <CalendarGrid calendar={calendar} />}
    </section>
  );
}
