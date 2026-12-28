import { MonitorSmartphone } from 'lucide-vue-next'
import './style.css'
import { host } from './host'
import RemoteAssist from './views/RemoteAssist.vue'
import RemoteAssistSettings from './views/RemoteAssistSettings.vue'

host.registerPlugin({
  id: 'remote_assist',
  routes: [{ path: '/remote-assist', name: 'PluginRemoteAssist', component: RemoteAssist }],
  menus: [{ path: '/remote-assist', label: '远程协助', icon: MonitorSmartphone }],
  settingsPanels: [{ id: 'remote-assist', title: '远程协助', icon: MonitorSmartphone, files: ['remote_assist.yaml'], component: RemoteAssistSettings }],
})
