%%%-------------------------------------------------------------------
%%% @doc charging_http
%%% GenServer managing the Cowboy HTTP listener lifecycle.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_http).
-behaviour(gen_server).

-export([
    start_link/0,
    start_link/1,
    get_port/0,
    stop/0,
    listen_ip/0,
    bind_ip/2
]).

-export([
    init/1,
    handle_call/3,
    handle_cast/2,
    handle_info/2,
    terminate/2,
    code_change/3
]).

-define(SERVER, ?MODULE).
-define(DEFAULT_PORT, 8085).

-record(state, {
    port :: pos_integer(),
    listener_ref :: atom()
}).

%%====================================================================
%% API Functions
%%====================================================================

start_link() ->
    Port = application:get_env(charging_service, http_port, ?DEFAULT_PORT),
    start_link(Port).

start_link(Port) ->
    gen_server:start_link({local, ?SERVER}, ?MODULE, [Port], []).

get_port() ->
    gen_server:call(?SERVER, get_port).

stop() ->
    gen_server:stop(?SERVER).

%%====================================================================
%% gen_server Callbacks
%%====================================================================

init([Port]) ->
    %% Without this, a shutdown skips terminate/2 and leaves the listener open
    process_flag(trap_exit, true),
    ListenerRef = charging_http_listener,
    Dispatch = cowboy_router:compile([
        {'_', [
            {"/[...]", charging_http_handler, []}
        ]}
    ]),
    
    %% Stop existing listener if any
    try cowboy:stop_listener(ListenerRef) catch _:_ -> ok end,

    case listen_ip() of
        {error, BindError} ->
            logger:error("[charging_http] Refusing to start the HTTP listener: ~p. The charging API is "
                         "unauthenticated; keep CHARGING_HOST=127.0.0.1 (the default) or set "
                         "CHARGING_ALLOW_REMOTE=1 to accept network exposure.", [BindError]),
            {stop, BindError};
        {ok, IP} ->
            TransportOpts = [{port, Port}, {ip, IP}] ++ [inet6 || tuple_size(IP) =:= 8],
            case start_listener(ListenerRef, TransportOpts, #{env => #{dispatch => Dispatch}}, 20) of
                {ok, _Pid} ->
                    logger:info("[charging_http] Cowboy HTTP listener running on ~s:~p",
                                [inet:ntoa(IP), Port]),
                    {ok, #state{port = Port, listener_ref = ListenerRef}};
                {error, Reason} ->
                    logger:error("[charging_http] Failed to start Cowboy on port ~p: ~p", [Port, Reason]),
                    {stop, Reason}
            end
    end.

%% After a crash the old socket may take a moment to close, so a busy port is retried for 1 s.
start_listener(Ref, TransportOpts, ProtocolOpts, Retries) ->
    case cowboy:start_clear(Ref, TransportOpts, ProtocolOpts) of
        {error, eaddrinuse} when Retries > 0 ->
            timer:sleep(50),
            start_listener(Ref, TransportOpts, ProtocolOpts, Retries - 1);
        Result ->
            Result
    end.

%% Listen address. The API is unauthenticated (anyone who can reach it can credit
%% accounts or reset the ledger), so it binds to loopback unless configured
%% otherwise: the CHARGING_HOST environment variable overrides the http_ip
%% application setting, and a non-loopback address additionally requires
%% CHARGING_ALLOW_REMOTE=1.
listen_ip() ->
    Configured = case os:getenv("CHARGING_HOST") of
        Unset when Unset =:= false; Unset =:= "" ->
            application:get_env(charging_service, http_ip, "127.0.0.1");
        Value ->
            Value
    end,
    bind_ip(Configured, os:getenv("CHARGING_ALLOW_REMOTE") =:= "1").

%% bind_ip(Address, AllowRemote) -> {ok, inet:ip_address()} | {error, Reason}
bind_ip(IP, AllowRemote) when is_tuple(IP) ->
    case is_loopback(IP) orelse AllowRemote of
        true -> {ok, IP};
        false -> {error, {remote_bind_not_allowed, inet:ntoa(IP)}}
    end;
bind_ip("localhost", AllowRemote) ->
    bind_ip({127, 0, 0, 1}, AllowRemote);
bind_ip(Address, AllowRemote) when is_list(Address) ->
    case inet:parse_strict_address(string:trim(Address)) of
        {ok, IP} -> bind_ip(IP, AllowRemote);
        {error, _} -> {error, {invalid_bind_address, Address}}
    end;
bind_ip(Address, AllowRemote) when is_binary(Address) ->
    bind_ip(binary_to_list(Address), AllowRemote).

is_loopback({127, _, _, _}) -> true;
is_loopback({0, 0, 0, 0, 0, 0, 0, 1}) -> true;
is_loopback(_) -> false.

handle_call(get_port, _From, State) ->
    {reply, {ok, State#state.port}, State};

handle_call(_Request, _From, State) ->
    {reply, {error, unknown_call}, State}.

handle_cast(_Msg, State) ->
    {noreply, State}.

handle_info(_Info, State) ->
    {noreply, State}.

terminate(_Reason, State) ->
    try cowboy:stop_listener(State#state.listener_ref) catch _:_ -> ok end,
    logger:info("[charging_http] Cowboy HTTP listener stopped"),
    ok.

code_change(_OldVsn, State, _Extra) ->
    {ok, State}.
