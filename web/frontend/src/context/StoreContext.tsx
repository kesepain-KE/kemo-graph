import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { createStoreClient, getStores, validId, type Catalog, type Store } from "../api/storeViews";

const primary: Store = {
  store_id: "default", display_name: "默认知识库", kind: "default",
  scope: null, available: true, read_only: false,
};
const initial: Catalog = { stores: [primary], warnings: [] };

export function selectedStore(search: string, stores: Store[]) {
  const values = new URLSearchParams(search).getAll("store");
  if (!values.length) return primary;
  if (values.length !== 1 || !validId(values[0])) return null;
  return stores.find(s => s.store_id === values[0] && s.kind === "portable" && s.available && s.read_only) ?? null;
}

export function storeUrl(path: string, id: string, params: Record<string, string> = {}) {
  const query = new URLSearchParams(params);
  if (id !== "default") query.set("store", id);
  return query.size ? path + "?" + query : path;
}

function binding(store: Store) {
  const id = store.store_id;
  return {
    id, portable: store.kind === "portable", client: createStoreClient(id),
    link: (path: string, params?: Record<string, string>) => storeUrl(path, id, params),
  };
}
const StoreContext = createContext({ ...binding(primary), catalog: initial });
export const useStore = () => useContext(StoreContext);

export function StoreSelector({ catalog, id }: { catalog: Catalog; id: string }) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  return <>
    <select className="store-select" aria-label="切换知识库" value={id}
      onChange={event => navigate(storeUrl(pathname, event.target.value))}>
      {!id && <option value="" disabled>请重新选择知识库</option>}
      {catalog.stores.map(s => <option key={s.store_id} value={s.store_id} disabled={!s.available}>
        {s.display_name}{s.read_only ? " · 只读" : ""}
      </option>)}
    </select>
    {catalog.warnings.length > 0 && <span role="status" title={catalog.warnings.join("；")} aria-label={catalog.warnings.join("；")}>⚠</span>}
  </>;
}

export function StoreProvider({ children }: { children: ReactNode }) {
  const { search } = useLocation();
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    getStores(controller.signal).then(data => {
      if (!controller.signal.aborted) setCatalog(data);
    }).catch(() => {
      if (!controller.signal.aborted) setCatalog({ stores: [primary], warnings: ["无法读取登记表"] });
    });
    return () => controller.abort();
  }, []);
  const store = selectedStore(search, catalog?.stores ?? []);
  const scope = useMemo(() => store && binding(store), [store]);
  const value = useMemo(() => scope && { ...scope, catalog: catalog ?? initial }, [scope, catalog]);
  useEffect(() => () => scope?.client.abortAll(), [scope]);
  if (!value) return <main className="store-page" role="alert">
    {catalog ? <><p>指定知识库无效或不可用，请重新选择。</p><StoreSelector catalog={catalog} id="" /></> : "正在核对知识库…"}
  </main>;
  return <StoreContext.Provider key={value.id} value={value}>{children}</StoreContext.Provider>;
}
