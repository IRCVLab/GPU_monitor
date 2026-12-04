<script lang="ts">
	import {
		HEAT_STEPS, addDays, calendarLayout, expandRanges, formatHours, formatPercent, heatLevel,
		type CalendarDay, type UsageCalendarResponse
	} from '$lib/utils/gpuUsage';

	const TOP_USERS = 8;
	const WEEKDAYS = ['월', '', '수', '', '금', '', ''];
	const WEEKDAY_NAMES = ['월', '화', '수', '목', '금', '토', '일'];

	let { data }: { data: UsageCalendarResponse } = $props();

	let expanded = $state(false);
	let scroller: HTMLDivElement | undefined = $state();
	let tip = $state<{ user: string; day: string; x: number; y: number } | null>(null);

	const layout = $derived(calendarLayout(data.start, data.end));
	const covered = $derived(expandRanges(data.coverage));
	const users = $derived(data.users.map((user) => ({ ...user, byDay: new Map<string, CalendarDay>(user.days.map((d) => [d[0], d])) })));
	const shown = $derived(expanded ? users : users.slice(0, TOP_USERS));
	const columns = $derived(layout.weeks.length);
	const tipEntry = $derived(tip ? users.find((u) => u.username === tip!.user)?.byDay.get(tip.day) : undefined);

	function describe(day: string): string {
		const weekday = WEEKDAY_NAMES[(new Date(`${day}T00:00:00Z`).getUTCDay() + 6) % 7];
		return `${day} (${weekday})`;
	}

	function show(event: Event) {
		const cell = (event.target as HTMLElement).closest<HTMLElement>('[data-day]');
		if (!cell?.dataset.user || !cell.dataset.day) {
			tip = null;
			return;
		}
		const box = cell.getBoundingClientRect();
		tip = { user: cell.dataset.user, day: cell.dataset.day, x: box.left + box.width / 2, y: box.top };
	}

	// Newest weeks matter most, so a phone opens scrolled to today.
	$effect(() => {
		void data;
		if (scroller) scroller.scrollLeft = scroller.scrollWidth;
	});
</script>

<svelte:window onscroll={() => (tip = null)} onclick={(e) => { if (!(e.target as HTMLElement).closest?.('[data-day]')) tip = null; }} />

{#if users.length}
	<div class="cal-scroll" bind:this={scroller} onscroll={() => (tip = null)}>
		<div class="cal-stack" role="presentation" onpointerover={show} onmouseleave={() => (tip = null)} onclick={show}>
			{#each shown as user (user.username)}
				<article class="cal-user" aria-label="{user.username} GPU 사용 달력">
					<header class="cal-head">
						<strong>{user.username}</strong>
						<span>{formatHours(user.gpu_hours)} <small>GPU·h</small></span>
						<span>활동 {user.active_days}<small>일</small></span>
					</header>
					<div class="cal-grid" style:--cols={columns}>
						{#each layout.months as month}
							<span class="cal-month" style:grid-column={month.column + 2}>{month.label}</span>
						{/each}
						{#each WEEKDAYS as label, row}
							<!-- every row gets a label cell, so the sticky column hides all scrolled cells beneath it -->
							<span class="cal-weekday" style:grid-row={row + 2}>{label}</span>
						{/each}
						{#each layout.weeks as week, c}
							{#each week as cell}
								{#if cell}
									{@const entry = user.byDay.get(cell.day)}
									<i
										class="cal-cell {entry ? `lv-${heatLevel(entry[1])}` : covered.has(cell.day) ? 'lv-0' : 'nodata'}"
										data-user={user.username}
										data-day={cell.day}
										style:grid-column={c + 2}
										style:grid-row={cell.row + 2}
									></i>
								{/if}
							{/each}
						{/each}
					</div>
				</article>
			{/each}
		</div>
	</div>
	{#if users.length > TOP_USERS}
		<button class="cal-more" onclick={() => (expanded = !expanded)} aria-expanded={expanded}>
			{expanded ? '접기' : `더 보기 (${users.length - TOP_USERS}명)`}
		</button>
	{/if}
	<ul class="usage-legend cal-legend">
		<li>적음<i class="cal-cell lv-1"></i><i class="cal-cell lv-2"></i><i class="cal-cell lv-3"></i><i class="cal-cell lv-4"></i>많음</li>
		<li class="cal-legend-note">하루 GPU 시간 {HEAT_STEPS[0]} · {HEAT_STEPS[1]} · {HEAT_STEPS[2]}h 기준 (24h = GPU 1대 종일)</li>
		<li><i class="cal-cell lv-0"></i>사용 없음</li>
		<li><i class="cal-cell nodata"></i>기록 없음</li>
	</ul>
	{#if tip}
		<div class="cal-tooltip" style:left={`${tip.x}px`} style:top={`${tip.y}px`} role="tooltip">
			<strong>{describe(tip.day)}</strong>
			{#if tipEntry}
				<span>{formatHours(tipEntry[1])} GPU·h · 평균 사용률 {formatPercent(tipEntry[2])}</span>
			{:else if covered.has(tip.day)}
				<span>사용 없음</span>
			{:else}
				<span>기록 없음 (수집되지 않은 날)</span>
			{/if}
		</div>
	{/if}
{:else}
	<p class="usage-empty">기간에 GPU를 사용한 기록이 없습니다.</p>
{/if}
