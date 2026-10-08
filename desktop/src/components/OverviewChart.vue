<script setup lang="ts">
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue'
import { init, use, type EChartsType } from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import { AriaComponent, GridComponent, TooltipComponent } from 'echarts/components'
import { SVGRenderer } from 'echarts/renderers'
import type { EChartsOption } from 'echarts'

// 只注册总览页面使用的图表、提示和 SVG 渲染器。
use([BarChart, LineChart, PieChart, AriaComponent, GridComponent, TooltipComponent, SVGRenderer])
const props = defineProps<{ option: EChartsOption; label: string }>()
const chartElement = ref<HTMLDivElement>()
let chart: EChartsType | undefined
let resizeObserver: ResizeObserver | undefined

/**
 * 初始化图表并同步配置和容器尺寸。
 * Args: 无。
 * Returns:
 *   undefined // 图表绘制到当前容器，未显示的容器等待尺寸变化
 */
function renderOverviewChart() {
  // 等待可见容器具备宽高后创建图表。
  const element = chartElement.value
  if (!element || element.clientWidth === 0 || element.clientHeight === 0) return
  chart ??= init(element, undefined, { renderer: 'svg' })

  // 更新所选时间范围并接续当前容器尺寸。
  chart.setOption(
    {
      ...props.option,
      animation: !window.matchMedia('(prefers-reduced-motion: reduce)').matches,
    },
    { notMerge: true },
  )
  chart.resize()
}

// 首次进入页面时绘制图表并监听布局变化。
onMounted(() => {
  renderOverviewChart()
  resizeObserver = new ResizeObserver(renderOverviewChart)
  resizeObserver.observe(chartElement.value!)
})
watch(() => props.option, renderOverviewChart)

// 返回缓存页面时恢复尺寸监听和图表布局。
onActivated(() => {
  resizeObserver?.observe(chartElement.value!)
  renderOverviewChart()
})
onDeactivated(() => {
  resizeObserver?.disconnect()
  chart?.dispatchAction({ type: 'hideTip' })
})

// 页面销毁时释放尺寸监听和图表实例。
onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = undefined
  chart?.dispose()
  chart = undefined
})
</script>

<template>
  <div ref="chartElement" class="overview-chart" role="img" :aria-label="label" />
</template>

<style scoped>
/* 图表使用父区域的宽度和固定的桌面展示高度。 */
.overview-chart {
  width: 100%;
  height: 232px;
  min-width: 0;
}
</style>
