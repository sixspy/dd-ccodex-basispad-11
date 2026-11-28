window.MarksView = {
  props: ["rows", "mtm", "instruments", "auditLogs", "writeLocks", "marginStates"],
  emits: ["refresh"],
  data() {
    return {
      form: { instrument_id: "", mark: "", index_price: "" },
      err: "",
      busy: false,
      lastBatch: "",
    };
  },
  computed: {
    // 标记子窗：盯市重算批次从跨表审计痕里取，只取保证金回写行
    recomputeBatches() {
      const logs = this.auditLogs || [];
      const seen = new Set();
      const out = [];
      for (const row of logs) {
        if (row.entity !== "margin_state" || !String(row.detail).startsWith("MTM-")) continue;
        const batch = String(row.detail).split(" ")[0];
        if (seen.has(batch)) continue;
        seen.add(batch);
        out.push({ batch, actor: row.actor, created_at: row.created_at, detail: row.detail });
      }
      return out.slice(0, 8);
    },
    contentions() {
      // 后到者只许争用痕
      return (this.auditLogs || []).filter(
        (r) => r.entity === "mtm_recompute" && r.action === "contend"
      ).slice(0, 6);
    },
    activeMutexes() {
      return (this.writeLocks || []).filter((r) => String(r.resource).startsWith("mtm_recompute:"));
    },
  },
  methods: {
    fmt(ts) {
      if (!ts) return "-";
      return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
    },
    async save() {
      this.err = "";
      this.busy = true;
      try {
        const out = await BasisAPI.upsertMark({
          instrument_id: Number(this.form.instrument_id),
          mark: Number(this.form.mark),
          index_price: Number(this.form.index_price),
        });
        this.lastBatch = "已提交，标记=" + out.mark + "，关联簿保证金同事务重算回写";
        this.$emit("refresh");
      } catch (e) {
        // 409 争用失败 / 500 回滚：正式区零改，明确提示而非假成功
        this.err = e.status === 409
          ? "盯市重算互斥争用失败，仅留争用痕，正式标记零改：" + e.message
          : "整笔回滚，标记与保证金零增：" + e.message;
      } finally {
        this.busy = false;
      }
    }
  },
  template: `
  <div>
    <div class="panel">
      <h3>更新标记价 <small class="meta">upsert 与关联簿保证金重算同事务同滚（甲路径）</small></h3>
      <div class="form-grid">
        <div><label>标的</label>
          <select v-model="form.instrument_id"><option value="">选择</option>
            <option v-for="i in instruments" :value="i.id">{{ i.symbol }}</option></select></div>
        <div><label>标记价</label><input v-model="form.mark" /></div>
        <div><label>指数价</label><input v-model="form.index_price" /></div>
      </div>
      <div class="row">
        <button class="btn" :disabled="busy" @click="save">{{ busy ? '盯市重算中…' : '写入并重算' }}</button>
        <span class="meta" v-if="lastBatch">{{ lastBatch }}</span>
      </div>
      <div class="err" v-if="err">{{ err }}</div>
    </div>

    <div class="panel">
      <h3>标记价</h3>
      <table>
        <thead><tr><th>标的</th><th>标记</th><th>指数</th><th>基差(bps)</th><th>状态</th><th>as_of</th></tr></thead>
        <tbody>
          <tr v-for="r in rows" :key="r.instrument_id">
            <td>{{ r.symbol || r.instrument_id }}</td><td>{{ r.mark }}</td><td>{{ r.index_price }}</td>
            <td>{{ r.basis_bps }}</td><td>{{ r.status }}</td><td class="meta">{{ fmt(r.as_of) }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h3>盯市未实现</h3>
      <table>
        <thead><tr><th>簿</th><th>标的</th><th>仓位</th><th>均价</th><th>标记</th><th>UPNL</th></tr></thead>
        <tbody>
          <tr v-for="(r,i) in mtm" :key="i">
            <td>{{ r.sleeve_id }}</td><td>{{ r.instrument_id }}</td><td>{{ r.qty }}</td>
            <td>{{ r.avg_entry }}</td><td>{{ r.mark }}</td><td>{{ Number(r.upnl).toFixed(2) }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h3>盯市重算批次 <small class="meta">重算与回写成对，跨表留痕（MTM 批次）</small></h3>
      <table>
        <thead><tr><th>批次</th><th>操作者</th><th>回写明细（权益/占用/可用/状态）</th><th>时间</th></tr></thead>
        <tbody>
          <tr v-for="b in recomputeBatches" :key="b.batch">
            <td>{{ b.batch }}</td><td>{{ b.actor }}</td><td class="meta">{{ b.detail }}</td><td class="meta">{{ fmt(b.created_at) }}</td>
          </tr>
          <tr v-if="!recomputeBatches.length"><td colspan="4" class="meta">暂无重算批次</td></tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h3>盯市重算互斥 <small class="meta">资源 mtm_recompute:instrument:{id}，后到者只许争用痕</small></h3>
      <table>
        <thead><tr><th>持锁资源</th><th>持有者</th><th>原因</th><th>到期</th></tr></thead>
        <tbody>
          <tr v-for="l in activeMutexes" :key="l.resource">
            <td>{{ l.resource }}</td><td>{{ l.holder }}</td><td>{{ l.reason }}</td><td class="meta">{{ fmt(l.expires_at) }}</td>
          </tr>
          <tr v-if="!activeMutexes.length"><td colspan="4" class="meta">当前无持锁</td></tr>
        </tbody>
      </table>
      <h4 style="margin-top:12px">争用痕（败方零改）</h4>
      <table>
        <thead><tr><th>操作者</th><th>标的</th><th>明细</th><th>时间</th></tr></thead>
        <tbody>
          <tr v-for="(c, i) in contentions" :key="i">
            <td>{{ c.actor }}</td><td>{{ c.entity_id }}</td><td class="meta">{{ c.detail }}</td><td class="meta">{{ fmt(c.created_at) }}</td>
          </tr>
          <tr v-if="!contentions.length"><td colspan="4" class="meta">暂无争用</td></tr>
        </tbody>
      </table>
    </div>
  </div>`
};
