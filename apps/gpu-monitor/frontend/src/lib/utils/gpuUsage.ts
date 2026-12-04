export type DayRange = { start: string; end: string };
export type Bucket = 'day' | 'week' | 'month';

export type UserUsage = {
	username: string;
	gpu_hours: number;
	presence_hours: number;
	share: number;
	avg_utilization: number | null;
	energy_kwh: number;
	active_days: number;
	servers: { server_id: number; server_name: string; gpu_hours: number }[];
};

export type UsageUsersResponse = {
	start: string;
	end: string;
	server_id: number | null;
	coverage: DayRange[];
	history: DayRange[];
	lab: { gpu_hours: number; idle_gpu_hours: number; avg_utilization: number | null; energy_kwh: number; users: number };
	users: UserUsage[];
};

export type UsageTimeseriesResponse = {
	start: string;
	end: string;
	bucket: Bucket;
	buckets: { start: string; days: number; covered_days: number }[];
	series: { username: string; gpu_hours: (number | null)[] }[];
	idle_gpu_hours: (number | null)[];
};

export type CalendarDay = [day: string, gpuHours: number, avgUtilization: number | null];

export type UsageCalendarResponse = {
	start: string;
	end: string;
	server_id: number | null;
	coverage: DayRange[];
	users: { username: string; gpu_hours: number; active_days: number; days: CalendarDay[] }[];
};

export type Stack = { username: string; values: (number | null)[] };

export const PRESETS = [
	{ days: 7, label: '7일' },
	{ days: 30, label: '30일' },
	{ days: 90, label: '90일' },
	{ days: 365, label: '1년' }
] as const;

/** Average utilization while held below this reads as "held but idle". */
export const LOW_UTILIZATION = 20;
export const OTHERS = '기타';
export const SERIES_SLOTS = 8;

const DAY_MS = 86_400_000;

export function seoulToday(now = Date.now()): string {
	return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Seoul' }).format(now);
}

export function addDays(day: string, days: number): string {
	return new Date(Date.parse(`${day}T00:00:00Z`) + days * DAY_MS).toISOString().slice(0, 10);
}

export function daysInclusive(from: string, to: string): number {
	return Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / DAY_MS) + 1;
}

export function presetRange(days: number, today: string): { from: string; to: string } {
	return { from: addDays(today, -(days - 1)), to: today };
}

/** Day bars up to two months, weeks up to a bit over a year, months beyond. */
export function bucketFor(from: string, to: string): Bucket {
	const days = daysInclusive(from, to);
	return days <= 62 ? 'day' : days <= 400 ? 'week' : 'month';
}

export function formatHours(hours: number): string {
	return hours < 10 ? hours.toFixed(1) : Math.round(hours).toLocaleString('en-US');
}

export function formatPercent(value: number | null): string {
	return value === null ? '—' : `${Math.round(value)}%`;
}

export function formatEnergy(kwh: number): string {
	return kwh >= 1000 ? `${(kwh / 1000).toFixed(1)} MWh` : `${kwh < 10 ? kwh.toFixed(1) : Math.round(kwh)} kWh`;
}

export function isHeldButIdle(avgUtilization: number | null): boolean {
	return avgUtilization !== null && avgUtilization < LOW_UTILIZATION;
}

export function bucketLabel(start: string, bucket: Bucket): string {
	const [year, month, day] = start.split('-');
	return bucket === 'month' ? `${year.slice(2)}.${month}` : `${month}/${day}`;
}

/** "2025-12-24 ~ 2026-03-22", with a range reaching yesterday or later shown as ongoing. */
export function coverageLabels(history: DayRange[], today: string): string[] {
	const yesterday = addDays(today, -1);
	return history.map(({ start, end }) => (end >= yesterday ? `${start} ~ 현재` : start === end ? start : `${start} ~ ${end}`));
}

/** Top users keep their own series; the rest fold into one "기타" series. Null buckets stay null. */
export function foldSeries(series: UsageTimeseriesResponse['series'], slots = SERIES_SLOTS): Stack[] {
	const total = (values: (number | null)[]) => values.reduce<number>((sum, v) => sum + (v ?? 0), 0);
	const ranked = [...series].sort((a, b) => total(b.gpu_hours) - total(a.gpu_hours));
	const kept: Stack[] = ranked.slice(0, slots).map((s) => ({ username: s.username, values: s.gpu_hours }));
	const rest = ranked.slice(slots);
	if (rest.length) {
		kept.push({
			username: OTHERS,
			values: rest[0].gpu_hours.map((v, i) => (v === null ? null : rest.reduce((sum, s) => sum + (s.gpu_hours[i] ?? 0), 0)))
		});
	}
	return kept;
}

/** Per bucket: stacked segments bottom-up and the total; null for a bucket without any data. */
export function stackBuckets(stacks: Stack[], covered: boolean[]): ({ total: number; segments: { username: string; from: number; value: number }[] } | null)[] {
	return covered.map((hasData, i) => {
		if (!hasData) return null;
		let from = 0;
		const segments = [];
		for (const stack of stacks) {
			const value = stack.values[i] ?? 0;
			if (value > 0) segments.push({ username: stack.username, from, value });
			from += value;
		}
		return { total: from, segments };
	});
}

/** A round axis maximum (1, 2 or 5 times a power of ten) at or above the largest bucket. */
export function niceMax(value: number): number {
	if (value <= 0) return 1;
	const power = 10 ** Math.floor(Math.log10(value));
	return ([1, 2, 5, 10].find((step) => step * power >= value) ?? 10) * power;
}

/** Upper bounds (exclusive) of heat levels 1-3 in GPU-hours: a part GPU-day, one GPU-day, three GPU-days. */
export const HEAT_STEPS = [4, 24, 72] as const;
export type HeatLevel = 0 | 1 | 2 | 3 | 4;

/** 0 for a recorded day without use, then 1-4 by GPU-hours held that day. */
export function heatLevel(hours: number): HeatLevel {
	if (hours <= 0) return 0;
	const below = HEAT_STEPS.findIndex((limit) => hours < limit);
	return (below === -1 ? 4 : below + 1) as HeatLevel;
}

export type CalendarCell = { day: string; row: number };
export type CalendarLayout = { weeks: (CalendarCell | null)[][]; months: { column: number; label: string }[] };

/** Monday-first week columns covering from..to; cells outside the range are null. */
export function calendarLayout(from: string, to: string): CalendarLayout {
	const mondayOffset = (day: string) => (new Date(`${day}T00:00:00Z`).getUTCDay() + 6) % 7;
	const first = addDays(from, -mondayOffset(from));
	const columns = Math.ceil((daysInclusive(first, to)) / 7);
	const weeks: (CalendarCell | null)[][] = [];
	const months: { column: number; label: string }[] = [];
	let shownMonth = '';
	for (let c = 0; c < columns; c++) {
		const week = Array.from({ length: 7 }, (_, row) => {
			const day = addDays(first, c * 7 + row);
			return day < from || day > to ? null : { day, row };
		});
		weeks.push(week);
		const lead = week.find((cell) => cell !== null);
		const month = lead?.day.slice(0, 7) ?? '';
		if (month !== shownMonth) {
			// A label needs about two columns; a month that starts on the last column of the range would collide.
			if (months.length && c - months[months.length - 1].column < 3) months.pop();
			months.push({ column: c, label: `${Number(month.slice(5))}월` });
			shownMonth = month;
		}
	}
	return { weeks, months };
}

/** Every day inside the inclusive ranges, for O(1) "was this day recorded" lookups. */
export function expandRanges(ranges: DayRange[]): Set<string> {
	const days = new Set<string>();
	for (const { start, end } of ranges) for (let day = start; day <= end; day = addDays(day, 1)) days.add(day);
	return days;
}
