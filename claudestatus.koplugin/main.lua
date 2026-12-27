--[[
Painel do Claude para KOReader.
Baixa, a cada N segundos, um PNG gerado pelo kindle_claude.py no PC
(http://IP:PORTA/status.png?w=..&h=..) e mostra em tela cheia.
Só redesenha a tela quando a imagem muda, então o e-ink não fica piscando.
Toque numa sessão para abrir a tela estilo terminal; setas navegam entre sessões.
Toque no cabeçalho para o menu (endereço, intervalo, tela, sair).
]]

local Blitbuffer = require("ffi/blitbuffer")
local ButtonDialog = require("ui/widget/buttondialog")
local CenterContainer = require("ui/widget/container/centercontainer")
local DataStorage = require("datastorage")
local Device = require("device")
local Dispatcher = require("dispatcher")
local Font = require("ui/font")
local FrameContainer = require("ui/widget/container/framecontainer")
local Geom = require("ui/geometry")
local GestureRange = require("ui/gesturerange")
local ImageWidget = require("ui/widget/imagewidget")
local InputContainer = require("ui/widget/container/inputcontainer")
local InputDialog = require("ui/widget/inputdialog")
local SpinWidget = require("ui/widget/spinwidget")
local TextBoxWidget = require("ui/widget/textboxwidget")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local Screen = Device.screen

local SETTINGS_KEY = "claudestatus"
local FULL_REFRESH_SECONDS = 300 -- refresh completo (anti-fantasma) a cada ~5 min, só se algo mudou
local TMP_FILE = DataStorage:getDataDir() .. "/cache/claudestatus.png"

local ROT = {
    landscape = Screen.DEVICE_ROTATED_CLOCKWISE or 1,
    landscape_inv = Screen.DEVICE_ROTATED_COUNTER_CLOCKWISE or 3,
    portrait = Screen.DEVICE_ROTATED_UPRIGHT or 0,
}
local ORIENT_ORDER = { "landscape", "landscape_inv", "portrait", "keep" }
local ORIENT_LABEL = {
    landscape = "Deitado",
    landscape_inv = "Deitado (invertido)",
    portrait = "Em pé",
    keep = "Igual ao KOReader",
}

local function loadSettings()
    local s = (G_reader_settings and G_reader_settings:readSetting(SETTINGS_KEY)) or {}
    if s.host == nil then s.host = "" end       -- ex.: 192.168.0.10:8765
    if s.interval == nil then s.interval = 5 end
    if s.orientation == nil then s.orientation = "landscape" end
    return s
end

local function saveSettings(s)
    if G_reader_settings then
        G_reader_settings:saveSetting(SETTINGS_KEY, s)
        if G_reader_settings.flush then G_reader_settings:flush() end
    end
end

-- HTTP com timeout curto (não pode travar a interface)
local function httpGet(url)
    local http = require("socket.http")
    local ltn12 = require("ltn12")
    local ok_su, socketutil = pcall(require, "socketutil")
    if ok_su and socketutil.set_timeout then
        socketutil:set_timeout(2, 4)
    else
        http.TIMEOUT = 3
    end
    local chunks = {}
    local ok, res, code, headers = pcall(http.request, { url = url, sink = ltn12.sink.table(chunks) })
    if ok_su and socketutil.reset_timeout then socketutil:reset_timeout() end
    if not ok then return nil, tostring(res) end
    if res ~= 1 and res ~= true then return nil, tostring(code) end
    if code ~= 200 then return nil, "HTTP " .. tostring(code) end
    return table.concat(chunks), nil, headers or {}
end

-- "ação|x0|y0|x1|y1;..." -> lista de regiões de toque
local function parseRegions(s)
    local out = {}
    for item in string.gmatch(s or "", "[^;]+") do
        local a, x0, y0, x1, y1 = item:match("^(.-)|(%-?%d+)|(%-?%d+)|(%-?%d+)|(%-?%d+)$")
        if a then
            table.insert(out, { action = a, x0 = tonumber(x0), y0 = tonumber(y0), x1 = tonumber(x1), y1 = tonumber(y1) })
        end
    end
    return out
end

-- Tela ------------------------------------------------------------------

local StatusScreen = InputContainer:extend{
    covers_fullscreen = true,
}

function StatusScreen:init()
    self.settings = loadSettings()
    self.tick_cb = function() self:refresh() end
    self.last_body = nil
    self.last_full = 0
    self.view = "overview"   -- ou "session:<id>" (tela estilo terminal)
    self.regions = {}
    self.dimen = Geom:new{ x = 0, y = 0, w = Screen:getWidth(), h = Screen:getHeight() }
    if Device:hasKeys() then
        self.key_events = { Close = { { Device.input.group.Back } } }
    end
    if Device:isTouchDevice() then
        self.ges_events = {
            TapMenu = { GestureRange:new{ ges = "tap", range = function() return self.dimen end } },
        }
    end
    if Screen.getRotationMode then self.orig_rotation = Screen:getRotationMode() end
    self:applyOrientation()
    self:showMessage("Conectando…")
    if UIManager.preventStandby then UIManager:preventStandby() end
end

function StatusScreen:applyOrientation()
    local o = self.settings.orientation
    local mode = (o == "keep") and self.orig_rotation or ROT[o]
    if mode and Screen.setRotationMode and Screen:getRotationMode() ~= mode then
        Screen:setRotationMode(mode)
    end
    self.dimen = Geom:new{ x = 0, y = 0, w = Screen:getWidth(), h = Screen:getHeight() }
    self.last_body = nil -- força baixar no tamanho novo
end

function StatusScreen:setContent(widget)
    if self.content and self.content.free then self.content:free() end
    self.content = widget
    self[1] = FrameContainer:new{
        width = self.dimen.w,
        height = self.dimen.h,
        padding = 0,
        bordersize = 0,
        background = Blitbuffer.COLOR_WHITE,
        CenterContainer:new{ dimen = Geom:new{ w = self.dimen.w, h = self.dimen.h }, widget },
    }
end

function StatusScreen:showMessage(text)
    self:setContent(TextBoxWidget:new{
        text = text,
        face = Font:getFace("cfont", 26),
        width = math.floor(self.dimen.w * 0.8),
        alignment = "center",
    })
    UIManager:setDirty(self, "full")
end

function StatusScreen:url()
    local host = self.settings.host:gsub("^https?://", ""):gsub("/+$", "")
    if not host:find(":") then host = host .. ":8765" end
    return string.format("http://%s/status.png?w=%d&h=%d&view=%s", host, self.dimen.w, self.dimen.h, self.view)
end

function StatusScreen:start()
    if self.settings.host == "" then
        self:showMessage("Toque na tela e configure o endereço do PC\n(aparece quando você roda o kindle_claude.py serve)")
        self:askHost()
        return
    end
    self:refresh()
end

function StatusScreen:refresh()
    UIManager:unschedule(self.tick_cb)
    if self.settings.host ~= "" then
        local body, err, headers = httpGet(self:url())
        if body then
            self.error_shown = false
            self.regions = parseRegions(headers["x-regions"])
            if headers["x-view"] and headers["x-view"] ~= "" then self.view = headers["x-view"] end
            if body ~= self.last_body then
                self.last_body = body
                local f = io.open(TMP_FILE, "wb")
                if not f then
                    TMP_FILE = "/tmp/claudestatus.png"
                    f = io.open(TMP_FILE, "wb")
                end
                if f then
                    f:write(body)
                    f:close()
                    self:setContent(ImageWidget:new{
                        file = TMP_FILE,
                        file_do_cache = false,
                        width = self.dimen.w,
                        height = self.dimen.h,
                    })
                    local now = os.time()
                    local full = now - self.last_full >= FULL_REFRESH_SECONDS
                    if full then self.last_full = now end
                    UIManager:setDirty(self, full and "full" or "ui")
                end
            end
        elseif not self.error_shown then
            self.error_shown = true
            self.last_body = nil
            self.regions = {}
            self:showMessage("Sem conexão com o PC\n" .. self.settings.host .. "\n\n" .. tostring(err)
                .. "\n\nConfira se o servidor está rodando, se o Kindle está no mesmo Wi-Fi"
                .. " e se o firewall libera a porta.\nToque na tela para ajustes.")
        end
    end
    UIManager:scheduleIn(self.settings.interval, self.tick_cb)
end

function StatusScreen:askHost()
    local dialog
    dialog = InputDialog:new{
        title = "Endereço do PC (IP:porta)",
        input = self.settings.host ~= "" and self.settings.host or "192.168.0.",
        input_hint = "192.168.0.10:8765",
        buttons = {
            {
                { text = "Cancelar", id = "close", callback = function() UIManager:close(dialog) end },
                {
                    text = "Salvar",
                    is_enter_default = true,
                    callback = function()
                        self.settings.host = dialog:getInputText():gsub("%s", "")
                        saveSettings(self.settings)
                        UIManager:close(dialog)
                        self.last_body = nil
                        self.error_shown = false
                        self:showMessage("Conectando a " .. self.settings.host .. "…")
                        UIManager:scheduleIn(0.5, function() self:refresh() end)
                    end,
                },
            },
        },
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function StatusScreen:goTo(view)
    self.view = view
    self.last_body = nil
    self.last_full = 0  -- troca de tela: refresh completo, sem fantasma
    self:refresh()
end

function StatusScreen:onTapMenu(_, ges)
    local pos = ges and ges.pos
    if pos and #self.regions > 0 then
        local best, area
        for _, r in ipairs(self.regions) do
            if pos.x >= r.x0 and pos.x <= r.x1 and pos.y >= r.y0 and pos.y <= r.y1 then
                local a = (r.x1 - r.x0) * (r.y1 - r.y0)
                if not area or a < area then best, area = r, a end
            end
        end
        if best then
            if best.action == "home" then
                self:goTo("overview")
                return true
            elseif best.action:sub(1, 5) == "open:" then
                self:goTo("session:" .. best.action:sub(6))
                return true
            end
            -- "menu" (cabeçalho) cai no menu abaixo
        end
    end
    return self:showMenu()
end

function StatusScreen:showMenu()
    local s = self.settings
    local dialog
    local function item(text, fn)
        return { { text = text, callback = function() UIManager:close(dialog); fn() end } }
    end
    dialog = ButtonDialog:new{
        buttons = {
            item("Atualizar agora", function() self.last_body = nil; self:refresh() end),
            item("Visão geral", function() self:goTo("overview") end),
            item("Endereço do PC: " .. (s.host ~= "" and s.host or "não configurado"), function() self:askHost() end),
            item("Atualizar a cada " .. s.interval .. " s", function()
                UIManager:show(SpinWidget:new{
                    title_text = "Atualização (segundos)",
                    value = s.interval, value_min = 2, value_max = 120, value_step = 1, value_hold_step = 5,
                    ok_text = "Salvar",
                    callback = function(w) s.interval = w.value; saveSettings(s); self:refresh() end,
                })
            end),
            item("Tela: " .. ORIENT_LABEL[s.orientation], function()
                local idx = 1
                for i, o in ipairs(ORIENT_ORDER) do if o == s.orientation then idx = i end end
                s.orientation = ORIENT_ORDER[idx % #ORIENT_ORDER + 1]
                saveSettings(s)
                self:applyOrientation()
                self:showMessage("Atualizando…")
                self:refresh()
            end),
            item("Sair", function() self:onClose() end),
            item("Fechar menu", function() end),
        },
    }
    UIManager:show(dialog)
    return true
end

function StatusScreen:onResume()
    -- voltando da suspensão: o Wi-Fi pode demorar; tenta logo e segue o laço
    self.last_body = nil
    UIManager:scheduleIn(2, self.tick_cb)
end

function StatusScreen:onClose()
    UIManager:unschedule(self.tick_cb)
    if UIManager.allowStandby then UIManager:allowStandby() end
    if self.content and self.content.free then self.content:free() end
    UIManager:close(self)
    if self.orig_rotation and Screen.setRotationMode and Screen:getRotationMode() ~= self.orig_rotation then
        Screen:setRotationMode(self.orig_rotation)
    end
    UIManager:setDirty("all", "full")
    return true
end

-- Plugin ----------------------------------------------------------------

local ClaudeStatus = WidgetContainer:extend{
    name = "claudestatus",
    is_doc_only = false,
}

function ClaudeStatus:onDispatcherRegisterActions()
    Dispatcher:registerAction("claudestatus_show", {
        category = "none",
        event = "ShowClaudeStatus",
        title = "Painel de agentes",
        general = true,
    })
end

function ClaudeStatus:init()
    self:onDispatcherRegisterActions()
    self.ui.menu:registerToMainMenu(self)
end

function ClaudeStatus:onShowClaudeStatus()
    local function open()
        local screen = StatusScreen:new{}
        UIManager:show(screen, "full")
        UIManager:nextTick(function() screen:start() end)
    end
    local ok, NetworkMgr = pcall(require, "ui/network/manager")
    if ok and NetworkMgr and NetworkMgr.runWhenOnline then
        NetworkMgr:runWhenOnline(open) -- liga o Wi-Fi se precisar
    else
        open()
    end
    return true
end

function ClaudeStatus:addToMainMenu(menu_items)
    menu_items.claude_status = {
        text = "Painel de agentes",
        sorting_hint = "tools",
        callback = function() self:onShowClaudeStatus() end,
    }
end

return ClaudeStatus
