window.SleevesView = {
  props: ["rows", "marginStates"],
  emits: ["refresh"],
  template: `
  <div class="panel">
    <h3>策略纸面簿 <small class="meta">保证金列为盯市重算同源回写值</small></h3>
    <table>
      <thead><tr><th>编码</th><th>名称</th><th>负责人</th><th>基盘权益</th><th>重算权益</th><th>占用</th><th>可用</th><th>风控状态</th><th>敞口上限</th><th>状态</th></tr></thead>
      <tbody>
        <tr v-for="r in rows" :key="r.id">
          <td>{{ r.code }}</td><td>{{ r.title }}</td><td>{{ r.owner }}</td>
          <td>{{ Number(r.base_equity).toFixed(2) }}</td>
          <td>{{ marginOf(r.id) ? Number(marginOf(r.id).equity).toFixed(2) : '-' }}</td>
          <td :class="{ bad: marginOf(r.id) && ['call','liquidating'].includes(marginOf(r.id).status) }">
            {{ marginOf(r.id) ? Number(marginOf(r.id).used_margin).toFixed(2) : '-' }}
          </td>
          <td :class="{ bad: marginOf(r.id) && Number(marginOf(r.id).available) < 0 }">
            {{ marginOf(r.id) ? Number(marginOf(r.id).available).toFixed(2) : '-' }}
          </td>
          <td>
            <span v-if="marginOf(r.id)" class="tag"
              :class="marginOf(r.id).status==='ok' ? 'ok' : (marginOf(r.id).status==='warn' ? 'warn' : 'bad')">
              {{ marginOf(r.id).status }}
            </span>
            <span v-else class="meta">-</span>
          </td>
          <td>{{ r.max_gross_exposure }}</td>
          <td><span class="tag" :class="r.status==='active'?'ok':(r.status==='frozen'?'warn':'')">{{ r.status }}</span></td>
        </tr>
      </tbody>
    </table>
  </div>`,
  methods: {
    marginOf(sleeveId) {
      return (this.marginStates || []).find((s) => s.sleeve_id === sleeveId) || null;
    }
  }
};
