import { app } from "../../../../scripts/app.js";
import { createCanvasStore } from "./canvas_upload.js";

app.registerExtension({
    name: "luy.vr360crop",
    async beforeRegisterNodeDef(nodeType, nodeData, app) {
        if (nodeData.name === "VR360Crop") {
            console.log("✅ 初始化360全景裁剪节点扩展");

            const onNodeCreated = nodeType.prototype.onNodeCreated;
            nodeType.prototype.onNodeCreated = function() {
                const r = onNodeCreated ? onNodeCreated.apply(this, arguments) : undefined;
                const node = this;

                this.cropData = "empty";
                this._iframeReady = false;
                this._resizeObserver = null;
                this._pendingInputImage = null;

                const cropDataWidget = this.widgets.find(w => w.name === "crop_data");
                if (cropDataWidget) {
                    cropDataWidget.hidden = true;
                    cropDataWidget.value = this.cropData;
                }

                // 截图 PNG 上传到服务器，crop_data 只保留文件名引用（见 canvas_upload.js）——
                // 禁止把 base64 持久化进工作流/草稿，否则撑爆 localStorage 草稿配额（“保存工作流草稿失败”）
                const canvasStore = createCanvasStore(node, cropDataWidget, [
                    { fileKey: "image_file", b64Key: "image_base64", suffix: "" },
                ]);

                this.widthWidget = this.widgets.find(w => w.name === "output_width");
                this.heightWidget = this.widgets.find(w => w.name === "output_height");

                const handleSizeChange = () => {
                    if (this._iframeReady && this.iframe && this.iframe.contentWindow) {
                        const w = this.widthWidget?.value || 1024;
                        const h = this.heightWidget?.value || 512;
                        this.iframe.contentWindow.postMessage({
                            type: 'SET_OUTPUT_SIZE',
                            width: w,
                            height: h
                        }, '*');
                    }
                };

                if (this.widthWidget) {
                    const origCb = this.widthWidget.callback;
                    this.widthWidget.callback = function(value) {
                        handleSizeChange();
                        if (origCb) origCb.call(this, value);
                    };
                }
                if (this.heightWidget) {
                    const origCb = this.heightWidget.callback;
                    this.heightWidget.callback = function(value) {
                        handleSizeChange();
                        if (origCb) origCb.call(this, value);
                    };
                }

                const iframe = document.createElement("iframe");
                iframe.style.width = "100%";
                iframe.style.height = "100%";
                iframe.style.border = "none";
                iframe.style.borderRadius = "8px";
                iframe.style.backgroundColor = "#111";
                iframe.style.pointerEvents = "auto";
                iframe.setAttribute("sandbox", "allow-scripts allow-same-origin");

                try {
                    iframe.src = "/CJ-Nodes/vr360_crop.html";
                } catch (e) {
                    console.error("❌ 创建VR360面板失败:", e);
                }

                const canvasWidget = this.addDOMWidget(
                    "vr360_canvas",
                    "360全景裁剪",
                    iframe,
                    {
                        getValue: () => node.cropData || "empty",
                        setValue: (v) => {
                            node.cropData = v;
                            if (cropDataWidget) cropDataWidget.value = v;
                        }
                    }
                );

                // 画布数据已由 crop_data 承载，DOM widget 不再序列化（否则工作流里存两份）
                canvasWidget.serialize = false;
                canvasWidget.options.serialize = false;

                // 高度跟随节点：不能给 DOM widget 写 computeSize（会退化成固定高度、拿不到弹性空间），
                // 只给最小高度，剩余高度由前端弹性分配（通用做法见 CJ-Nodes/AGENTS.md）
                iframe.style.setProperty("--comfy-widget-min-height", "380px");
                if (canvasWidget.element) canvasWidget.element.style.pointerEvents = "auto";
                this.iframe = iframe;

                this.initResizeObserver = function() {
                    if (this._resizeObserver) this._resizeObserver.disconnect();
                    const target = canvasWidget.element || this.element || iframe;
                    if (target && window.ResizeObserver) {
                        this._resizeObserver = new ResizeObserver(() => {
                            if (this._iframeReady && this.iframe.contentWindow) {
                                this.iframe.contentWindow.postMessage({type: 'RESIZE_CANVAS'}, '*');
                            }
                        });
                        this._resizeObserver.observe(target);
                    }
                };

                // 把 crop_data（截图引用 + 视角）下发给面板。
                // 注意：DRAW_CANVAS_READY 可能早于 widgets_values 应用（见 AGENTS.md），
                // 所以 onConfigure 里也要再补一次，否则重开工作流视角回不到上次的位置。
                const syncCropDataToIframe = () => {
                    if (!this._iframeReady || !this.iframe || !this.iframe.contentWindow) return;
                    const raw = cropDataWidget ? cropDataWidget.value : node.cropData;
                    if (!raw || raw === "empty") return;
                    this.iframe.contentWindow.postMessage({ type: 'SET_CROP_DATA', data: raw }, '*');
                };

                const handleMessage = (e) => {
                    if (e.source !== iframe.contentWindow) return;
                    const data = e.data;
                    switch(data.type) {
                        case 'DRAW_CANVAS_READY':
                            this._iframeReady = true;
                            const w = this.widthWidget?.value || 1024;
                            const h = this.heightWidget?.value || 512;
                            iframe.contentWindow.postMessage({type: 'SET_OUTPUT_SIZE', width: w, height: h}, '*');
                            syncCropDataToIframe();
                            setTimeout(syncCropDataToIframe, 300);
                            if (this._pendingInputImage) {
                                iframe.contentWindow.postMessage({
                                    type: 'SET_PANORAMA',
                                    data: this._pendingInputImage,
                                }, '*');
                                this._pendingInputImage = null;
                            }
                            setTimeout(() => this.initResizeObserver(), 500);
                            break;
                        case 'CROP_DATA_UPDATE':
                            // push() 同步剥离 base64 并防抖上传，crop_data 始终只存文件名引用
                            canvasStore.push(data.data);
                            node.cropData = cropDataWidget.value;
                            canvasWidget.value = node.cropData;
                            node.flags = node.flags || {};
                            node.flags.dirty = true;
                            if (app && app.graph) app.graph.setDirtyCanvas(true, true);
                            break;
                        case 'PANORAMA_UPLOADED':
                            break;
                        case 'LOG':
                            console.log("[VR360Crop]", data.data);
                            break;
                    }
                };
                window.addEventListener('message', handleMessage);

                const origOnRemoved = this.onRemoved;
                this.onRemoved = function() {
                    window.removeEventListener('message', handleMessage);
                    if (this._resizeObserver) this._resizeObserver.disconnect();
                    if (origOnRemoved) origOnRemoved.apply(this, arguments);
                };

                // 工作流加载后 widgets_values 才就位：再同步一次视角（iframe 若未就绪，READY 分支会兜）
                const origOnConfigure = this.onConfigure;
                this.onConfigure = function() {
                    const r = origOnConfigure ? origOnConfigure.apply(this, arguments) : undefined;
                    if (cropDataWidget) node.cropData = cropDataWidget.value;
                    syncCropDataToIframe();
                    setTimeout(syncCropDataToIframe, 500);
                    return r;
                };

                const origOnExecuted = this.onExecuted;
                this.onExecuted = function(message) {
                    if (origOnExecuted) origOnExecuted.apply(this, arguments);
                    if (message && message.vr360_input_image && message.vr360_input_image[0]) {
                        const imgB64 = message.vr360_input_image[0];
                        if (this._iframeReady && this.iframe && this.iframe.contentWindow) {
                            this.iframe.contentWindow.postMessage({
                                type: 'SET_PANORAMA',
                                data: imgB64,
                            }, '*');
                        } else {
                            this._pendingInputImage = imgB64;
                        }
                    }
                };

                this.setSize([600, 650]);
                return r;
            };
        }
    }
});

console.log("✅ 360全景裁剪节点扩展加载完成（luy分类）");
