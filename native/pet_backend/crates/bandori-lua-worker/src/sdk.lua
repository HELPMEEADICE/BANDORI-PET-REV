-- The module is compiled into the worker. The transport and callback table
-- live in closures, never in the plugin's global environment.
local plugin_id, rpc = ...
local function call(method, params)
    local ok, result = rpc(method, params)
    if not ok then error(result, 0) end
    return result
end
local callbacks, sequence = {}, 0
local function new_id()
    sequence = sequence + 1
    return tostring(sequence)
end

local function register(method, field, params, fn)
    assert(type(fn) == "function", "callback must be a function")
    local id = new_id()
    params[field] = id
    call(method, params)
    callbacks[id] = fn
    return id
end

local function unregister(method, field, id, params)
    params[field] = id
    call(method, params)
    callbacks[id] = nil
end

local ctx = {
    plugin_id = plugin_id,
    events = {
        on = function(event, fn, priority)
            return register("events.subscribe", "subscription_id",
                { event = event, priority = priority or 0 }, fn)
        end,
        off = function(id)
            unregister("events.unsubscribe", "subscription_id", id, {})
        end,
        emit = function(event, payload)
            return call("events.emit", { event = event, payload = payload or {} })
        end,
    },
    services = {
        call = function(service, payload)
            return call("services.call", { service = service, payload = payload })
        end,
        call_next = function(service, payload)
            return call("services.call_next", { service = service, payload = payload })
        end,
        register = function(name, fn, priority, permission)
            return register("services.register", "registration_id",
                { name = name, priority = priority or 0, permission = permission or "" }, fn)
        end,
        unregister = function(name, id)
            unregister("services.unregister", "registration_id", id, { name = name })
        end,
    },
    ui = {
        register = function(spec)
            local copy = {}
            for k, v in pairs(spec) do copy[k] = v end
            if not copy.id or copy.id == "" then copy.id = new_id() end
            call("ui.register", { spec = copy })
            return copy.id
        end,
        update = function(id, patch)
            call("ui.update", { component_id = id, patch = patch })
        end,
        remove = function(id)
            call("ui.remove", { component_id = id })
        end,
    },
    storage = {
        get = function(key, default)
            local value = call("storage.get", { key = tostring(key) })
            if value == nil then return default end
            return value
        end,
        set = function(key, value)
            call("storage.set", { key = tostring(key), value = value })
        end,
        delete = function(key) call("storage.delete", { key = tostring(key) }) end,
        keys = function() return call("storage.keys", {}) end,
    },
    network = {
        request = function(request) return call("network.request", request) end,
    },
    filesystem = {
        read_text = function(path, encoding)
            return call("filesystem.read_text", { path = path, encoding = encoding or "utf-8" })
        end,
        write_text = function(path, text, encoding)
            call("filesystem.write_text", { path = path, text = text, encoding = encoding or "utf-8" })
        end,
        list = function(path) return call("filesystem.list", { path = path or "." }) end,
    },
    temporary = {
        read = function(reference, offset, size)
            return call("temporary.read", { reference = reference, offset = offset, size = size })
        end,
        release = function(reference) call("temporary.release", { reference = reference }) end,
    },
    log = {},
}

for _, kind in ipairs({"commands", "tools"}) do
    ctx[kind] = {
        register = function(spec, fn)
            return register(kind .. ".register", "registration_id", { spec = spec }, fn)
        end,
        unregister = function(id)
            unregister(kind .. ".unregister", "registration_id", id, {})
        end,
    }
end

for _, level in ipairs({"debug", "info", "warning", "error"}) do
    ctx.log[level] = function(message)
        call("log.write", { level = level, message = tostring(message) })
    end
end

return ctx, function(id, payload)
    local handler = callbacks[id]
    if handler == nil then error("callback no longer registered") end
    return handler(payload)
end
