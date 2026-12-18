const styles = {
  transfer: { mark: "tx", icon: "send", color: "#8ce1bc" },
  block: { mark: "block", icon: "boxes", color: "#a9c5ff" },
  work: { mark: "pow", icon: "zap", color: "#eaba80" },
  storage: { mark: "io", icon: "database", color: "#c5aff5" },
  state: { mark: "state", icon: "check", color: "#8ce1bc" },
  warning: { mark: "alert", icon: "circle-alert", color: "#f4a48f" },
};

const operations = {
  PrepareTransaction: ["Подготовка перевода", "transfer", "TX"],
  Ed25519: ["Подпись Ed25519", "transfer", "TX"],
  SubmitTransaction: ["Отправка перевода", "transfer", "TX"],
  push_tx: ["Передан перевод", "transfer", "TX"],
  Txs: ["Переданы переводы", "transfer", "TX"],
  transaction: ["Обмен транзакцией", "transfer", "TX"],
  Mempool: ["Добавлено в мемпул", "state", "POOL"],
  MempoolAccepted: ["Принят в мемпул", "state", "POOL"],
  PENDING: ["В мемпуле", "state", "POOL"],
  GetBlockTemplate: ["Выдан шаблон блока", "work", "POW"],
  SubmitBlock: ["Кандидат от майнера", "work", "POW"],
  push_block: ["Передан блок", "block", "BLOCK"],
  block: ["Обмен блоком", "block", "BLOCK"],
  blocks: ["Пакет блоков", "block", "BLOCKS"],
  get_blocks: ["Запрос родителя", "block", "SYNC"],
  TipChanged: ["Обновлена вершина цепочки", "block", "TIP"],
  PutBlock: ["Запись блока на шард", "storage", "WRITE"],
  GetBlock: ["Чтение блока с шарда", "storage", "READ"],
  CONFIRMED: ["Подтверждена", "state", "CONF"],
  FINALIZED: ["Финализирована", "state", "FINAL"],
  REJECTED: ["Отклонена", "warning", "REJECT"],
  Reorg: ["Реорганизация цепочки", "warning", "REORG"],
  Partition: ["Разрыв связей", "warning", "P2P"],
  ScenarioProbe: ["Запрос статуса по gRPC", "transfer", "RPC"],
  ScenarioResult: ["Результат проверки", "state", "CHECK"],
  DemoDelivery: ["Вторая нода видит перевод", "transfer", "P2P"],
  DemoBlock: ["Общий канонический блок", "block", "BLOCK"],
  hello: ["Рукопожатие пиров", "state", "P2P"],
  Handshake: ["Рукопожатие пиров", "state", "P2P"],
  inventory: ["Обмен мемпулами", "transfer", "POOL"],
  MempoolInv: ["Объявление мемпула", "transfer", "POOL"],
  GetMempool: ["Запрос мемпула", "transfer", "POOL"],
  GetTxs: ["Запрос транзакций", "transfer", "TX"],
  GetBlocks: ["Запрос блоков", "block", "BLOCK"],
  hashes: ["Сверка цепочки", "block", "SYNC"],
  GetBalance: ["Сверка балансов", "state", "CHECK"],
  Restart: ["Перезапуск узла", "state", "NODE"],
  NodeJoin: ["Добавление ноды", "state", "NODE"],
  Retry: ["Повтор на шард", "storage", "RETRY"],
  "Fork choice": ["Выбор ветви", "block", "FORK"],
  Reject: ["Блок отклонён", "warning", "REJECT"],
  Stop: ["Остановка узла", "warning", "STOP"],
  Deadline: ["Потеря ответа", "warning", "DROP"],
  Timeout: ["Таймаут узла", "warning", "TIME"],
  P2P: ["Изоляция узла", "warning", "P2P"],
  X2: ["Блок без родителя", "warning", "SYNC"],
};

export function describeActivity(op, tone) {
  const operation = Object.hasOwn(operations, op) ? operations[op] : null;
  const warning = tone === "warn" || tone === "error";
  if (!operation && !warning) return null;
  const [title, type, tag] = operation || [op, "warning", "ALERT"];
  return { ...(warning ? styles.warning : styles[type]), title, tag };
}
