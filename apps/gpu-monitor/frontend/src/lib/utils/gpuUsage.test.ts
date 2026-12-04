// @ts-ignore Node types are provided by the test runner.
import assert from 'node:assert/strict';
// @ts-ignore Node types are provided by the test runner.
import test from 'node:test';
// @ts-expect-error TS5097: native TypeScript tests resolve explicit suffixes.
import { OTHERS, calendarLayout, expandRanges, heatLevel, bucketFor, bucketLabel, coverageLabels, daysInclusive, foldSeries, formatEnergy, formatHours, formatPercent, isHeldButIdle, niceMax, presetRange, seoulToday, stackBuckets } from './gpuUsage.ts';

test('today follows Asia/Seoul, not UTC', () => {
	assert.equal(seoulToday(Date.parse('2026-12-03T15:30:00Z')), '2026-12-04');
	assert.equal(seoulToday(Date.parse('2026-12-03T14:30:00Z')), '2026-12-03');
});

test('presets end today and span exactly their days', () => {
	assert.deepEqual(presetRange(7, '2026-12-04'), { from: '2026-11-28', to: '2026-12-04' });
	const year = presetRange(365, '2026-12-04');
	assert.equal(daysInclusive(year.from, year.to), 365);
});

test('bucket size grows with the range', () => {
	assert.equal(bucketFor('2026-11-05', '2026-12-04'), 'day');
	assert.equal(bucketFor('2025-12-05', '2026-12-04'), 'week');
	assert.equal(bucketFor('2024-12-05', '2026-12-04'), 'month');
	assert.equal(bucketLabel('2026-12-07', 'week'), '12/07');
	assert.equal(bucketLabel('2026-12-01', 'month'), '26.12');
});

test('numbers format for the table', () => {
	assert.equal(formatHours(3.14), '3.1');
	assert.equal(formatHours(1234.6), '1,235');
	assert.equal(formatPercent(null), '—');
	assert.equal(formatPercent(19.6), '20%');
	assert.equal(formatEnergy(5.25), '5.3 kWh');
	assert.equal(formatEnergy(2500), '2.5 MWh');
});

test('low utilization while held is flagged', () => {
	assert.equal(isHeldButIdle(19.9), true);
	assert.equal(isHeldButIdle(20), false);
	assert.equal(isHeldButIdle(null), false);
});

test('coverage ranges read as dates, the current one as ongoing', () => {
	assert.deepEqual(
		coverageLabels(
			[
				{ start: '2025-12-24', end: '2026-03-22' },
				{ start: '2026-07-12', end: '2026-07-12' },
				{ start: '2026-11-16', end: '2026-12-03' }
			],
			'2026-12-04'
		),
		['2025-12-24 ~ 2026-03-22', '2026-07-12', '2026-11-16 ~ 현재']
	);
});

test('series beyond the slots fold into others and keep no-data buckets null', () => {
	const series = [
		{ username: 'small', gpu_hours: [1, null, 0] },
		{ username: 'big', gpu_hours: [10, null, 5] },
		{ username: 'tiny', gpu_hours: [0.5, null, 2] }
	];
	assert.deepEqual(foldSeries(series, 1), [
		{ username: 'big', values: [10, null, 5] },
		{ username: OTHERS, values: [1.5, null, 2] }
	]);
	assert.deepEqual(foldSeries(series, 3).map((s) => s.username), ['big', 'tiny', 'small']);
});

test('stacks are bottom-up and uncovered buckets stay empty, not zero', () => {
	const buckets = stackBuckets(
		[
			{ username: 'a', values: [2, null, 0] },
			{ username: 'b', values: [3, null, 0] }
		],
		[true, false, true]
	);
	assert.deepEqual(buckets[0], { total: 5, segments: [{ username: 'a', from: 0, value: 2 }, { username: 'b', from: 2, value: 3 }] });
	assert.equal(buckets[1], null);
	assert.deepEqual(buckets[2], { total: 0, segments: [] });
	assert.equal(niceMax(0), 1);
	assert.equal(niceMax(37), 50);
	assert.equal(niceMax(120), 200);
});

test('heat levels read relative to a GPU-day', () => {
	assert.deepEqual([0, 0.5, 3.9, 4, 23.9, 24, 71.9, 72, 190].map(heatLevel), [0, 1, 1, 2, 2, 3, 3, 4, 4]);
});

test('a year fits 53 Monday-first week columns and Sunday ends the last one', () => {
	const { from, to } = presetRange(365, '2026-12-04');
	const { weeks, months } = calendarLayout(from, to);
	assert.equal(weeks.length, 53);
	assert.equal(weeks[0].find((cell) => cell)?.day, from);
	assert.equal(weeks[52].filter((cell) => cell).at(-1)?.day, '2026-12-04');
	assert.equal(weeks[52][6], null); // 2026-12-04 is a Friday, so Saturday and Sunday are not drawn
	assert.equal(weeks[0][0], null);
	assert.equal(weeks[1][0]?.row, 0);
	assert.deepEqual(months.map((m) => m.label).slice(0, 3), ['12월', '1월', '2월']);
});

test('a short leading month label yields to the next month', () => {
	const { months } = calendarLayout('2026-11-29', '2026-12-31');
	assert.deepEqual(months.map((m) => [m.column, m.label]), [[2, '12월']]);
});

test('coverage ranges expand to day sets', () => {
	const days = expandRanges([{ start: '2026-11-30', end: '2026-12-02' }, { start: '2026-12-10', end: '2026-12-10' }]);
	assert.deepEqual([...days], ['2026-11-30', '2026-12-01', '2026-12-02', '2026-12-10']);
});
