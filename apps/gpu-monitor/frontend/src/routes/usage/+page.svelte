<script lang="ts">
	import { onMount } from 'svelte';
	import DashboardHeader from '$lib/components/DashboardHeader.svelte';
	import UsageCalendars from '$lib/components/UsageCalendars.svelte';
	import { getServersWithOptions, getUsageCalendar, getUsageTimeseries, getUsageUsers } from '$lib/api';
	import { dashboardLayoutWidth } from '$lib/stores/dashboardPrefs';
	import { themeMode, toggleThemeMode } from '$lib/stores/theme';
	import type { ServerRecord } from '$lib/types';
	import {
		OTHERS, PRESETS, LOW_UTILIZATION, bucketFor, bucketLabel, coverageLabels, daysInclusive, foldSeries,
		formatEnergy, formatHours, formatPercent, isHeldButIdle, niceMax, presetRange, seoulToday, stackBuckets,
		type UsageCalendarResponse, type UsageTimeseriesResponse, type UsageUsersResponse
	} from '$lib/utils/gpuUsage';
	import '$lib/styles/monitor-dashboard.css';
	import '$lib/styles/usage.css';

	const today = seoulToday();
	let preset = $state<number | 'custom'>(30);
	let customFrom = $state(presetRange(30, today).from);
	let customTo = $state(today);
	let serverId = $state<number | undefined>(undefined);
	let servers = $state<ServerRecord[]>([]);
	let users = $state<UsageUsersResponse | null>(null);
	let series = $state<UsageTimeseriesResponse | null>(null);
	let calendar = $state<UsageCalendarResponse | null>(null);
	let calendarSpan = $state<'year' | 'selected'>('year');
	let calendarError = $state(false);
	let loading = $state(true);
	let error = $state('');
	let hovered = $state<number | null>(null);
	let plotWidth = $state(900);

	const range = $derived(preset === 'custom' ? { from: customFrom, to: customTo } : presetRange(preset, today));
	const calendarRange = $derived(calendarSpan === 'year' ? presetRange(365, today) : range);
	const rangeValid = $derived(Boolean(range.from && range.to && range.from <= range.to));
	const coveredDays = $derived(users ? users.coverage.reduce((sum, r) => sum + daysInclusive(r.start, r.end), 0) : 0);
	const stacks = $derived(series ? foldSeries(series.series) : []);
	const colorOf = $derived(new Map(stacks.map((s, i) => [s.username, s.username === OTHERS ? 'var(--usage-other)' : `var(--usage-series-${i + 1})`])));
	const columns = $derived(series ? stackBuckets(stacks, series.buckets.map((b) => b.covered_days > 0)) : []);
	const yMax = $derived(niceMax(Math.max(0, ...columns.map((c) => c?.total ?? 0))));

	const left = 52, top = 12, bottom = 28, height = 260;
	const plotRight = $derived(Math.max(320, plotWidth) - 8);
	const slot = $derived(columns.length ? (plotRight - left) / columns.length : 0);
	const barWidth = $derived(Math.max(2, Math.min(36, slot * 0.72)));
	const y = (value: number) => height - bottom - (value / yMax) * (height - bottom - top);
	const labelEvery = $derived(Math.max(1, Math.ceil(columns.length / Math.max(2, Math.floor((plotRight - left) / 56)))));

	let controller: AbortController | undefined;
	async function load() {
		if (!rangeValid) return;
		controller?.abort();
		const current = new AbortController();
		controller = current;
		loading = true;
		error = '';
		const params = { ...range, server_id: serverId };
		try {
			const [u, s] = await Promise.all([
				getUsageUsers(params, { signal: current.signal }),
				getUsageTimeseries({ ...params, bucket: bucketFor(range.from, range.to) }, { signal: current.signal })
			]);
			if (controller !== current) return;
			users = u;
			series = s;
		} catch {
			if (controller === current) error = '통계를 불러오지 못했습니다.';
		} finally {
			if (controller === current) loading = false;
		}
	}

	let calendarController: AbortController | undefined;
	async function loadCalendar() {
		calendarController?.abort();
		const current = new AbortController();
		calendarController = current;
		calendarError = false;
		try {
			const result = await getUsageCalendar({ ...calendarRange, server_id: serverId }, { signal: current.signal });
			if (calendarController === current) calendar = result;
		} catch {
			if (calendarController === current) calendarError = true;
		}
	}

	$effect(() => {
		if (calendarRange.from > calendarRange.to) return;
		void calendarRange.from; void calendarRange.to; void serverId;
		void loadCalendar();
	});

	$effect(() => {
		void range.from; void range.to; void serverId;
		void load();
	});

	onMount(() => {
		getServersWithOptions().then((list) => (servers = list)).catch(() => {});
		return () => { controller?.abort(); calendarController?.abort(); };
	});
</script>

<svelte:head><title>통계 · IRCV Monitor</title><meta name="description" content="사용자별 GPU 사용 시간, 점유 중 사용률, 에너지" /></svelte:head>

<div class="usage-page" class:usage-layout-full={$dashboardLayoutWidth === 'full'}>
	<DashboardHeader shellClass={$dashboardLayoutWidth === 'full' ? 'w-full' : 'max-w-7xl mx-auto'} navigationLabel="통계">
		{#snippet identity()}<h1>GPU <span class="ops-identity__long">통계</span></h1>{/snippet}
		{#snippet networkControls()}{/snippet}
		{#snippet actions()}
			<a class="ops-utility-action ops-suite-link" href="/">GPU</a>
			<a class="ops-utility-action ops-suite-link" href="/system">System</a>
			<button class="ops-mode-action" onclick={toggleThemeMode} aria-label={$themeMode === 'dark' ? '라이트 모드로 전환' : '다크 모드로 전환'}>
				<span class="ops-mode-icon-stack" aria-hidden="true"><svg class:active={$themeMode === 'dark'} class="ops-mode-icon ops-mode-icon--sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4" /><path d="M12 2v2 M12 20v2 m-7.07-15.07 1.41 1.41 m11.32 11.32 1.41 1.41 M2 12h2 M20 12h2 m-14.66 5.66-1.41 1.41 m12.73-14.14-1.41 1.41" /></svg><svg class:active={$themeMode === 'light'} class="ops-mode-icon ops-mode-icon--moon" viewBox="0 0 24 24" fill="currentColor"><path d="M20.2 14.3A7.9 7.9 0 0 1 9.7 3.8a.8.8 0 0 0-.8-1.1 9.6 9.6 0 1 0 12.4 12.4.8.8 0 0 0-1.1-.8Z" /></svg></span>
			</button>
		{/snippet}
	</DashboardHeader>

	<main class="usage-shell">
		<div class="usage-toolbar">
			<div class="usage-presets" role="group" aria-label="기간">
				{#each PRESETS as option}
					<button class:active={preset === option.days} aria-pressed={preset === option.days} onclick={() => (preset = option.days)}>{option.label}</button>
				{/each}
				<button class:active={preset === 'custom'} aria-pressed={preset === 'custom'} onclick={() => (preset = 'custom')}>직접</button>
			</div>
			<p class="usage-range">{range.from} ~ {range.to}<span>{daysInclusive(range.from, range.to)}일</span></p>
			{#if preset === 'custom'}
				<label>시작 <input type="date" bind:value={customFrom} max={customTo} /></label>
				<label>끝 <input type="date" bind:value={customTo} min={customFrom} max={today} /></label>
			{/if}
			<label class="usage-server">서버
				<select bind:value={serverId}>
					<option value={undefined}>전체</option>
					{#each servers as server}<option value={server.id}>{server.name}</option>{/each}
				</select>
			</label>
		</div>

		{#if users}
			<aside class="usage-note">
				<strong>기록이 있는 기간</strong>
				<span class="usage-history">{#each coverageLabels(users.history, today) as label}<span>{label}</span>{/each}</span>
				<small>그 사이 기간은 기록이 없어 비어 있습니다. 선택 기간 {daysInclusive(range.from, range.to)}일 중 {coveredDays}일에 기록이 있습니다.</small>
			</aside>
		{/if}
		{#if error}<div class="usage-error" role="alert">{error} <button onclick={() => void load()}>다시 시도</button></div>{/if}

		{#if users}
			<section class="usage-tiles" aria-label="기간 합계">
				<div><span>사용 GPU 시간</span><strong>{formatHours(users.lab.gpu_hours)}<small>h</small></strong></div>
				<div><span>유휴 GPU 시간</span><strong>{formatHours(users.lab.idle_gpu_hours)}<small>h</small></strong>
					{#if users.lab.gpu_hours + users.lab.idle_gpu_hours > 0}<em>전체의 {formatPercent((100 * users.lab.idle_gpu_hours) / (users.lab.gpu_hours + users.lab.idle_gpu_hours))}</em>{/if}</div>
				<div><span>점유 중 평균 사용률</span><strong>{formatPercent(users.lab.avg_utilization)}</strong></div>
				<div><span>GPU 에너지</span><strong>{formatEnergy(users.lab.energy_kwh)}</strong></div>
				<div><span>사용자</span><strong>{users.lab.users}<small>명</small></strong></div>
			</section>
		{/if}

		<section class="usage-card" aria-label="기간별 GPU 사용 시간">
			<header><h2>사용자별 GPU 시간</h2><span>{series ? { day: '일별', week: '주별', month: '월별' }[series.bucket] : ''} · GPU·h</span></header>
			<div class="usage-plot" bind:clientWidth={plotWidth}>
				{#if series && columns.length}
					<svg viewBox={`0 0 ${plotRight + 8} ${height}`} style:height={`${height}px`} role="img" aria-label="사용자별 GPU 시간 누적 막대 그래프">
						<defs><pattern id="usage-nodata" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="6" class="usage-hatch" /></pattern></defs>
						{#each [0, 0.5, 1] as f}
							<line x1={left} x2={plotRight} y1={y(f * yMax)} y2={y(f * yMax)} class="usage-grid" />
							<text x={left - 8} y={y(f * yMax) + 4} text-anchor="end" class="usage-axis">{f === 0 ? '0' : formatHours(f * yMax)}</text>
						{/each}
						{#each columns as column, i}
							{@const x = left + i * slot + (slot - barWidth) / 2}
							<g role="presentation" onmouseenter={() => (hovered = i)} onmouseleave={() => (hovered = null)}>
								<rect x={left + i * slot} y={top} width={slot} height={height - bottom - top} class="usage-hit" />
								{#if column === null}
									<rect {x} y={top} width={barWidth} height={height - bottom - top} fill="url(#usage-nodata)" class="usage-nodata" />
								{:else}
									{#each column.segments as segment}
										<rect {x} y={y(segment.from + segment.value) + 1} width={barWidth} height={Math.max(0, y(segment.from) - y(segment.from + segment.value) - 2)} rx="2" fill={colorOf.get(segment.username)} />
									{/each}
								{/if}
							</g>
							{#if i % labelEvery === 0}<text x={left + i * slot + slot / 2} y={height - 8} text-anchor="middle" class="usage-axis">{bucketLabel(series.buckets[i].start, series.bucket)}</text>{/if}
						{/each}
					</svg>
					{#if hovered !== null}
						{@const column = columns[hovered]}
						{@const bucket = series.buckets[hovered]}
						<div class="usage-tooltip" style:left={`${Math.min(Math.max(left + hovered * slot + slot / 2, 90), plotRight - 90)}px`}>
							<strong>{bucket.start}{series.bucket !== 'day' ? ` (${series.bucket === 'week' ? '주' : '월'})` : ''}</strong>
							{#if column === null}<span>기록 없음</span>
							{:else}
								<span>합계 {formatHours(column.total)} h{bucket.covered_days < bucket.days ? ` · 기록 ${bucket.covered_days}/${bucket.days}일` : ''}</span>
								{#each [...column.segments].reverse() as segment}<span class="usage-tooltip-row"><i style:background={colorOf.get(segment.username)}></i>{segment.username}<b>{formatHours(segment.value)}</b></span>{/each}
							{/if}
						</div>
					{/if}
				{:else if !loading}<p class="usage-empty">기간에 기록이 없습니다.</p>{/if}
			</div>
			{#if stacks.length}
				<ul class="usage-legend">
					{#each stacks as stack}<li><i style:background={colorOf.get(stack.username)}></i>{stack.username}</li>{/each}
					<li><i class="usage-legend-nodata"></i>기록 없음</li>
				</ul>
			{/if}
		</section>

		<section class="usage-card" aria-label="사용자별 잔디">
			<header>
				<h2>사용자별 잔디</h2>
				<span class="usage-calendar-span">
					<span class="usage-presets" role="group" aria-label="잔디 기간">
						<button class:active={calendarSpan === 'year'} aria-pressed={calendarSpan === 'year'} onclick={() => (calendarSpan = 'year')}>최근 1년</button>
						<button class:active={calendarSpan === 'selected'} aria-pressed={calendarSpan === 'selected'} onclick={() => (calendarSpan = 'selected')}>선택 기간</button>
					</span>
					<span>{calendarRange.from} ~ {calendarRange.to} · 하루 GPU 시간</span>
				</span>
			</header>
			{#if calendarError}<div class="usage-error" role="alert">잔디를 불러오지 못했습니다. <button onclick={() => void loadCalendar()}>다시 시도</button></div>{/if}
			{#if calendar}<UsageCalendars data={calendar} />{:else if !calendarError}<p class="usage-empty">불러오는 중…</p>{/if}
		</section>

		{#if users}
			<section class="usage-card" aria-label="사용자 순위">
				<header><h2>사용자 순위</h2><span>점유 중 사용률 {LOW_UTILIZATION}% 미만은 '점유 중 유휴'로 표시</span></header>
				{#if users.users.length}
					<div class="usage-table-wrap">
						<table class="usage-table">
							<thead><tr><th>#</th><th>사용자</th><th class="num">GPU 시간</th><th>점유율</th><th class="num">평균 사용률</th><th class="num">에너지</th><th class="num">활동일</th><th>주요 서버</th></tr></thead>
							<tbody>
								{#each users.users as user, i}
									<tr>
										<td class="rank">{i + 1}</td>
										<td class="user"><i style:background={colorOf.get(user.username) ?? 'var(--usage-other)'}></i>{user.username}</td>
										<td class="num">{formatHours(user.gpu_hours)} h</td>
										<td class="share"><span class="usage-share-bar"><span style:width={`${Math.max(1, user.share * 100)}%`}></span></span>{formatPercent(user.share * 100)}</td>
										<td class="num">{formatPercent(user.avg_utilization)}{#if isHeldButIdle(user.avg_utilization)}<span class="usage-flag" title="GPU를 점유했지만 평균 사용률이 {LOW_UTILIZATION}% 미만">점유 중 유휴</span>{/if}</td>
										<td class="num">{formatEnergy(user.energy_kwh)}</td>
										<td class="num">{user.active_days}</td>
										<td class="servers">{user.servers.slice(0, 3).map((s) => `${s.server_name} ${formatHours(s.gpu_hours)}h`).join(' · ')}</td>
									</tr>
								{/each}
							</tbody>
						</table>
					</div>
				{:else}<p class="usage-empty">기간에 GPU를 사용한 기록이 없습니다.</p>{/if}
				<p class="usage-footnote">한 GPU를 여러 명이 함께 쓰면 그 시간을 사람 수로 나눕니다. 수집 간격이 5분을 넘게 끊기면 그 구간은 1분으로만 계산합니다.</p>
			</section>
		{/if}
	</main>
</div>
