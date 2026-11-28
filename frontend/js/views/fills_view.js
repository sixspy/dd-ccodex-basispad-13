window.FillsView = {
  props: ["rows", "quarantine"],
  computed: {
    legalRows() { return (this.rows || []).filter((r) => r.legal !== false); },
    illegalRows() { return this.quarantine || []; }
  },
  template: `
  <div>
    <div class="panel">
      <h3>成交回报</h3>
      <p class="meta">只列合法成交。限价与成交价同册联查：同一行同时显示限价点与成交价点；越价行永不进入本表。</p>
      <table>
        <thead><tr><th>编码</th><th>委托</th><th>簿</th><th>标的</th><th>方向</th><th>限价</th><th>成交价</th><th>数量</th><th>手续费</th><th>来源</th><th>限价核验</th></tr></thead>
        <tbody>
          <tr v-for="r in legalRows" :key="r.id">
            <td>{{ r.code }}</td><td>{{ r.ticket_id }}</td><td>{{ r.sleeve_id }}</td><td>{{ r.instrument_id }}</td>
            <td>{{ r.side }}</td><td>{{ r.limit_price ?? "—" }}</td><td>{{ r.price }}</td><td>{{ r.qty }}</td>
            <td>{{ r.fee }}</td><td>{{ r.source }}</td>
            <td><span class="tag ok">{{ r.limit_price == null ? "非限价" : "未越价" }}</span></td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h3>隔离册（越价影子 / 历史越价）</h3>
      <p class="meta">此册只做可审计展示，绝不并入正式成交回报，也不参与总览计数。</p>
      <table>
        <thead><tr><th>编码</th><th>委托</th><th>方向</th><th>限价点</th><th>越价点</th><th>数量</th><th>来源</th><th>隔离原因</th></tr></thead>
        <tbody>
          <tr v-for="r in illegalRows" :key="r.id">
            <td>{{ r.code }}</td><td>{{ r.ticket_id }}</td><td>{{ r.side }}</td>
            <td>{{ r.limit_price ?? "—" }}</td>
            <td><span class="tag bad">{{ r.price }}</span></td>
            <td>{{ r.qty }}</td><td>{{ r.source }}</td>
            <td>{{ r.reason || r.quarantine_reason }}</td>
          </tr>
          <tr v-if="!illegalRows.length"><td colspan="8" class="meta">无隔离成交</td></tr>
        </tbody>
      </table>
    </div>
  </div>`
};
