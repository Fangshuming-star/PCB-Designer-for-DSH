/**
 * Cordis 入口：薄壳，真正的实现在 ../lib/index.js。
 *
 * `name` 与 `inject` 必须在这里静态导出：加载器在 `apply` 之前就要读它们，
 * 缺一个注入服务会导致 `apply` 静默不被调用。
 */
export { name, inject, apply } from '../lib/index.js'
