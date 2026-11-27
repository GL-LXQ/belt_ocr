import { createApp } from 'vue'
import { createRouter, createWebHashHistory } from 'vue-router'
import ElementPlus from 'element-plus'
import chineseLocale from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import App from './App.vue'
import RealtimeView from './views/RealtimeView.vue'
import HistoryView from './views/HistoryView.vue'
import AbnormalView from './views/AbnormalView.vue'
import MachinesView from './views/MachinesView.vue'
import CameraDebugView from './views/CameraDebugView.vue'
import ConfigurationView from './views/ConfigurationView.vue'
import './style.css'

// 顶部菜单切换地址时，在主窗口显示对应页面。
const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', redirect: '/overview' },
    {
      path: '/overview',
      component: () => import('./views/OverviewView.vue'),
      meta: { title: '数据总览', eyebrow: 'DETECTION OVERVIEW' },
    },
    {
      path: '/realtime',
      component: RealtimeView,
      meta: { title: '实时监测', eyebrow: 'LIVE OPERATIONS' },
    },
    {
      path: '/history',
      component: HistoryView,
      meta: { title: '历史记录', eyebrow: 'CYCLE HISTORY' },
    },
    {
      path: '/abnormal',
      component: AbnormalView,
      meta: { title: '异常事件', eyebrow: 'EVENT TRACEABILITY' },
    },
    {
      path: '/camera-debug',
      component: CameraDebugView,
      meta: { title: '调试相机', eyebrow: 'CAMERA DEBUG' },
    },
    {
      path: '/machines',
      component: MachinesView,
      meta: { title: '机器管理', eyebrow: 'CONNECTED EQUIPMENT' },
    },
    {
      path: '/configuration',
      component: ConfigurationView,
      meta: { title: '系统配置', eyebrow: 'SYSTEM PREFERENCES' },
    },
  ],
})
// 注册统一的中文控件并挂载业务路由。
createApp(App).use(ElementPlus, { locale: chineseLocale }).use(router).mount('#app')
