%%%-------------------------------------------------------------------
%%% @doc charging_server
%%% Core gen_server for the Erlang/OTP Telecom Charging & Balance Service.
%%% Manages subscriber account state, reservations, transaction ledger,
%%% rating execution, and financial reconciliation.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_server).
-behaviour(gen_server).

-include("charging_types.hrl").

%% API exports
-export([
    start_link/0,
    start_link/1,
    get_balance/1,
    quote_rate/5,
    reserve/4,
    consume/3,
    refund/2,
    leg_key/2,
    charge_call/1,
    topup/3,
    topup/4,
    get_transactions/1,
    get_all_accounts/0,
    get_all_tariffs/0,
    reconcile/0,
    get_metrics/0,
    reset_state/0,
    crash_worker/0
]).

%% gen_server callbacks
-export([
    init/1,
    handle_call/3,
    handle_cast/2,
    handle_info/2,
    terminate/2,
    code_change/3
]).

-define(SERVER, ?MODULE).
-define(MAX_QUANTITY, 1.0e15).
-define(HOLD_TTL_SECONDS, 3600).
-define(TERMINATING_SUFFIX, <<"#terminating">>).

-record(state, {
    accounts = #{} :: #{binary() => #account{}},
    tariffs = [] :: [#tariff{}],
    rate_plans = [] :: [#rate_plan{}],
    reservations = #{} :: #{binary() => #reservation{}},
    transactions = [] :: [#transaction{}],
    operation_counters = #{} :: #{binary() => non_neg_integer()},
    start_time :: integer()
}).

%%====================================================================
%% API Functions
%%====================================================================

start_link() ->
    start_link([]).

start_link(Opts) ->
    gen_server:start_link({local, ?SERVER}, ?MODULE, Opts, []).

-spec get_balance(binary()) -> {ok, map()} | {error, term()}.
get_balance(AccountId) ->
    gen_server:call(?SERVER, {get_balance, AccountId}).

-spec quote_rate(binary(), binary(), binary(), binary(), number()) -> {ok, map()} | {error, term()}.
quote_rate(AccountId, Destination, ServiceType, DNN, Units) ->
    gen_server:call(?SERVER, {quote_rate, AccountId, Destination, ServiceType, DNN, Units}).

-spec reserve(binary(), binary(), binary(), float()) -> {ok, map()} | {error, term()}.
reserve(AccountId, SessionId, ServiceType, EstimatedAmount) ->
    gen_server:call(?SERVER, {reserve, AccountId, SessionId, ServiceType, EstimatedAmount}).

-spec consume(binary(), binary(), float()) -> {ok, map()} | {error, term()}.
consume(AccountId, SessionId, ActualCharge) ->
    gen_server:call(?SERVER, {consume, AccountId, SessionId, ActualCharge}).

-spec refund(binary(), binary()) -> {ok, map()} | {error, term()}.
refund(AccountId, SessionId) ->
    gen_server:call(?SERVER, {refund, AccountId, SessionId}).

-spec charge_call(map()) -> {ok, map()} | {error, term()}.
charge_call(CallMap) when is_map(CallMap) ->
    gen_server:call(?SERVER, {charge_call, CallMap}).

-spec topup(binary(), float(), binary()) -> {ok, map()} | {error, term()}.
topup(AccountId, Amount, Description) ->
    topup(AccountId, Amount, Description, undefined).

-spec topup(binary(), float(), binary(), binary() | undefined) -> {ok, map()} | {error, term()}.
topup(AccountId, Amount, Description, ReferenceId) ->
    gen_server:call(?SERVER, {topup, AccountId, Amount, Description, ReferenceId}).

-spec get_transactions(binary()) -> {ok, [map()]} | {error, term()}.
get_transactions(AccountId) ->
    gen_server:call(?SERVER, {get_transactions, AccountId}).

-spec get_all_accounts() -> {ok, [map()]}.
get_all_accounts() ->
    gen_server:call(?SERVER, get_all_accounts).

-spec get_all_tariffs() -> {ok, [map()]}.
get_all_tariffs() ->
    gen_server:call(?SERVER, get_all_tariffs).

-spec reconcile() -> {ok, map()}.
reconcile() ->
    gen_server:call(?SERVER, reconcile).

-spec get_metrics() -> {ok, map()}.
get_metrics() ->
    gen_server:call(?SERVER, get_metrics).

-spec reset_state() -> ok.
reset_state() ->
    gen_server:call(?SERVER, reset_state).

-spec crash_worker() -> no_return().
crash_worker() ->
    gen_server:cast(?SERVER, crash_worker).

%%====================================================================
%% gen_server Callbacks
%%====================================================================

init(_Opts) ->
    case load_ledger(init_seed_state()) of
        {ok, State} ->
            log_started(),
            {ok, State};
        {error, Reason} ->
            %% Never fall back to seed balances over an unreadable ledger
            logger:error("[charging_server] Refusing to start: ledger ~s: ~0P", [ledger_file(), Reason, 10]),
            {stop, {ledger_unreadable, Reason}}
    end.

log_started() ->
    logger:info("[charging_server] OTP Charging Server started successfully (PID: ~p, ledger: ~s)",
                [self(), case ledger_file() of false -> "memory only"; F -> F end]).

%% An exception raised while handling one malformed request must not terminate
%% the process: without a ledger file a restart would re-seed every account.
%% Failed requests are logged and answered with an error instead. A changed
%% ledger is written to disk before the caller is answered; if that fails the
%% change is dropped and the caller gets an error.
handle_call(Request, From, State) ->
    try
        {reply, Reply, NewState} = dispatch_call(Request, From, expire_holds(State)),
        ok = save_ledger(State, NewState),
        {reply, Reply, NewState}
    catch
        Class:Reason:Stacktrace ->
            %% Depth-limited so the log line never dumps the whole ledger state.
            logger:error("[charging_server] Request ~0P failed with ~p:~0P; ledger state preserved~n~0P",
                         [Request, 20, Class, Reason, 20, Stacktrace, 12]),
            {reply, {error, internal_error}, State}
    end.

dispatch_call({get_balance, AccountId}, _From, State) ->
    {Reply, NewState} = do_get_balance(AccountId, State),
    {reply, Reply, inc_op(<<"balance_inquiry">>, NewState)};

dispatch_call({quote_rate, AccountId, Dest, ServiceType, DNN, Units}, _From, State) ->
    {Reply, NewState} = do_quote_rate(AccountId, Dest, ServiceType, DNN, Units, State),
    {reply, Reply, inc_op(<<"rating_quote">>, NewState)};

dispatch_call({reserve, AccountId, SessionId, ServiceType, Amount}, _From, State) ->
    {Reply, NewState} = do_reserve(AccountId, SessionId, ServiceType, Amount, State),
    {reply, Reply, inc_op(<<"reservation_hold">>, NewState)};

dispatch_call({consume, AccountId, SessionId, ActualCharge}, _From, State) ->
    {Reply, NewState} = do_consume(AccountId, SessionId, ActualCharge, State),
    {reply, Reply, inc_op(<<"reservation_consume">>, NewState)};

dispatch_call({refund, AccountId, SessionId}, _From, State) ->
    {Reply, NewState} = do_refund(AccountId, SessionId, State),
    {reply, Reply, inc_op(<<"reservation_refund">>, NewState)};

dispatch_call({charge_call, CallMap}, _From, State) ->
    {Reply, NewState} = do_charge_call(CallMap, State),
    {reply, Reply, inc_op(<<"call_charged">>, NewState)};

dispatch_call({topup, AccountId, Amount, Description}, _From, State) ->
    {Reply, NewState} = do_topup(AccountId, Amount, Description, undefined, State),
    {reply, Reply, inc_op(<<"account_topup">>, NewState)};

dispatch_call({topup, AccountId, Amount, Description, ReferenceId}, _From, State) ->
    {Reply, NewState} = do_topup(AccountId, Amount, Description, ReferenceId, State),
    {reply, Reply, inc_op(<<"account_topup">>, NewState)};

dispatch_call({get_transactions, AccountId}, _From, State) ->
    Reply = do_get_transactions(AccountId, State),
    {reply, Reply, inc_op(<<"transactions_query">>, State)};

dispatch_call(get_all_accounts, _From, State) ->
    AccountsList = [account_to_map(A) || A <- maps:values(State#state.accounts)],
    {reply, {ok, AccountsList}, State};

dispatch_call(get_all_tariffs, _From, State) ->
    TariffsList = [tariff_to_map(T) || T <- State#state.tariffs],
    {reply, {ok, TariffsList}, State};

dispatch_call(reconcile, _From, State) ->
    AccountsList = maps:values(State#state.accounts),
    Reply = charging_reconcile:audit(AccountsList, State#state.transactions),
    {reply, Reply, inc_op(<<"reconciliation">>, State)};

dispatch_call(get_metrics, _From, State) ->
    Reply = do_get_metrics(State),
    {reply, {ok, Reply}, State};

dispatch_call(reset_state, _From, State) ->
    case ledger_file() of
        false -> {reply, ok, init_seed_state()};
        _ -> {reply, {error, persistent_ledger}, State}
    end;

dispatch_call(_Request, _From, State) ->
    {reply, {error, unknown_call}, State}.

handle_cast(crash_worker, _State) ->
    logger:warning("[charging_server] Fault simulation triggered. Crashing process for OTP supervisor test..."),
    exit(simulated_worker_fault);

handle_cast(_Msg, State) ->
    {noreply, State}.

handle_info(_Info, State) ->
    {noreply, State}.

terminate(Reason, _State) ->
    logger:info("[charging_server] Terminating: ~p", [Reason]),
    ok.

code_change(_OldVsn, State, _Extra) ->
    {ok, State}.

%%====================================================================
%% Ledger Persistence (CHARGING_LEDGER_FILE; unset = memory only)
%%====================================================================

ledger_file() ->
    case os:getenv("CHARGING_LEDGER_FILE") of
        "" -> false;
        Value -> Value
    end.

load_ledger(Seed) ->
    case ledger_file() of
        false -> {ok, Seed};
        File ->
            case file:read_file(File) of
                {error, enoent} -> {ok, Seed};
                {error, Reason} -> {error, Reason};
                {ok, Bin} ->
                    try binary_to_term(Bin) of
                        {charging_ledger, 1, Crc, Data} when is_binary(Data) ->
                            Crc = erlang:crc32(Data),
                            {Accounts, Reservations, Transactions} = binary_to_term(Data),
                            %% Older versions stored a numeric session id as an integer
                            {ok, Seed#state{
                                accounts = Accounts,
                                reservations = maps:from_list(
                                    [{text_key(K), H#reservation{session_id = text_key(K)}}
                                     || {K, H} <- maps:to_list(Reservations)]),
                                transactions = [T#transaction{reference_id = text_key(T#transaction.reference_id)}
                                                || T <- Transactions]}};
                        _ -> {error, unknown_format}
                    catch
                        _:_ -> {error, corrupt}
                    end
            end
    end.

text_key(Key) when is_integer(Key) -> integer_to_binary(Key);
text_key(Key) -> Key.

save_ledger(Old, New) ->
    Ledger = {New#state.accounts, New#state.reservations, New#state.transactions},
    Unchanged = Ledger =:= {Old#state.accounts, Old#state.reservations, Old#state.transactions},
    case ledger_file() of
        File when File =:= false; Unchanged -> ok;
        File ->
            Data = term_to_binary(Ledger),
            Tmp = File ++ ".tmp",
            ok = filelib:ensure_dir(File),
            {ok, Fd} = file:open(Tmp, [write, raw, binary]),
            ok = file:change_mode(Tmp, 8#600),
            ok = file:write(Fd, term_to_binary({charging_ledger, 1, erlang:crc32(Data), Data})),
            ok = file:sync(Fd),
            ok = file:close(Fd),
            file:rename(Tmp, File)
    end.

%%====================================================================
%% Internal Business Logic Handlers
%%====================================================================

init_seed_state() ->
    Accounts = charging_storage:default_accounts(),
    Tariffs = charging_storage:default_tariffs(),
    RatePlans = charging_storage:default_rate_plans(),
    Transactions = charging_storage:default_transactions(),
    
    AccountMap = maps:from_list([{A#account.id, A} || A <- Accounts]),
    
    #state{
        accounts = AccountMap,
        tariffs = Tariffs,
        rate_plans = RatePlans,
        reservations = #{},
        transactions = Transactions,
        operation_counters = #{},
        start_time = erlang:system_time(second)
    }.

do_get_balance(AccountId, State) ->
    case resolve_account(AccountId, State) of
        {ok, Account} ->
            {{ok, account_to_map(Account)}, State};
        {error, not_found} ->
            {{error, account_not_found}, State}
    end.

do_quote_rate(AccountId, Dest, ServiceType, DNN, RawUnits, State) ->
    case {resolve_account(AccountId, State), parse_units(RawUnits)} of
        {{error, not_found}, _} ->
            {{error, account_not_found}, State};
        {_, {error, Reason}} ->
            {{error, Reason}, State};
        {{ok, Account}, {ok, Units}} ->
            case charging_rating:rate_usage(Account, Dest, ServiceType, DNN, Units, State#state.tariffs) of
                {ok, RatedEvent} ->
                    QuoteMap = #{
                        <<"account_id">> => RatedEvent#rated_event.account_id,
                        <<"tariff_id">> => RatedEvent#rated_event.tariff_id,
                        <<"service_type">> => RatedEvent#rated_event.service_type,
                        <<"destination_type">> => RatedEvent#rated_event.destination_type,
                        <<"source_units">> => RatedEvent#rated_event.source_units,
                        <<"billable_units">> => RatedEvent#rated_event.billable_units,
                        <<"setup_charge">> => RatedEvent#rated_event.setup_charge,
                        <<"usage_charge">> => RatedEvent#rated_event.usage_charge,
                        <<"total_charge">> => RatedEvent#rated_event.total_charge,
                        <<"currency">> => RatedEvent#rated_event.currency,
                        <<"explanation">> => RatedEvent#rated_event.explanation
                    },
                    {{ok, QuoteMap}, State};
                {error, Reason} ->
                    {{error, Reason}, State}
            end
    end.

do_reserve(AccountId, RawSessionId, ServiceType, Amount, State) ->
    AmountF = round4(to_float(Amount)),
    case {normalize_session_id(RawSessionId), resolve_account(AccountId, State)} of
        _ when AmountF =< 0.0 ->
            {{error, invalid_amount}, State};
        {missing, _} ->
            {{error, missing_session_id}, State};
        {invalid, _} ->
            {{error, invalid_session_id}, State};
        {_, {error, not_found}} ->
            {{error, account_not_found}, State};
        {{ok, SessionId}, {ok, Account}} ->
            HoldStatus = case maps:find(SessionId, State#state.reservations) of
                {ok, #reservation{status = S}} -> S;
                error -> none
            end,
            %% A released or expired hold may be taken again; a billed leg may not.
            Taken = lists:member(HoldStatus, [<<"ACTIVE">>, <<"CONSUMED">>]),
            Charged = find_leg_charge(SessionId, Account#account.id, State) =/= none,
            Active = Account#account.status =:= <<"ACTIVE">>,
            if
                Taken -> {{error, duplicate_session_id}, State};
                Charged -> {{error, already_charged}, State};
                not Active -> {{error, account_not_active}, State};
                Account#account.balance_available < AmountF -> {{error, insufficient_balance}, State};
                true -> hold_balance(Account, SessionId, ServiceType, AmountF, State)
            end
    end.

hold_balance(Account, SessionId, ServiceType, AmountF, State) ->
    OldAvail = Account#account.balance_available,
    NewAvail = round4(OldAvail - AmountF),
    NewRes = round4(Account#account.balance_reserved + AmountF),
    Now = current_iso8601(),
    Reservation = #reservation{
        id = generate_id(<<"res-">>),
        account_id = Account#account.id,
        session_id = SessionId,
        service_type = ServiceType,
        reserved_amount = AmountF,
        expires_at = erlang:system_time(second) + ?HOLD_TTL_SECONDS,
        created_at = Now
    },
    Tx = #transaction{
        id = generate_id(<<"tx-res-">>),
        account_id = Account#account.id,
        transaction_type = <<"RESERVE">>,
        balance_before = OldAvail,
        balance_after = NewAvail,
        reference_type = <<"reservation">>,
        reference_id = SessionId,
        description = iolist_to_binary(io_lib:format("Session reservation hold (~.4f LAB)", [AmountF])),
        created_at = Now
    },
    Result = #{
        <<"status">> => <<"ACTIVE">>,
        <<"reservation_id">> => Reservation#reservation.id,
        <<"session_id">> => SessionId,
        <<"account_id">> => Account#account.id,
        <<"reserved_amount">> => AmountF,
        <<"available_balance">> => NewAvail,
        <<"reserved_balance">> => NewRes,
        <<"currency">> => Account#account.currency
    },
    Updated = Account#account{balance_available = NewAvail, balance_reserved = NewRes, updated_at = Now},
    {{ok, Result}, store(Updated, Reservation, Tx, State)}.

do_consume(AccountId, SessionId, ActualCharge, State) ->
    %% A non-numeric charge must be rejected, not coerced to 0.0: coercion would
    %% close the reservation as CONSUMED and refund the full hold for free.
    case {safe_to_float(ActualCharge), find_open_hold(AccountId, SessionId, State)} of
        {{ok, RawCharge}, {ok, Account, Hold}} when RawCharge >= 0.0 ->
            ChargeF = round4(RawCharge),
            Description = iolist_to_binary(io_lib:format("Consumed reservation: charge for ~s (~.4f LAB)",
                                                         [Hold#reservation.service_type, ChargeF])),
            case bill_leg(Hold#reservation.session_id, Account, Hold, ChargeF, <<"rated_usage">>, Description, State) of
                {error, Reason} ->
                    {{error, Reason}, State};
                {ok, Tx, Updated, NewState} ->
                    {{ok, #{
                        <<"status">> => <<"CONSUMED">>,
                        <<"account_id">> => Updated#account.id,
                        <<"session_id">> => Hold#reservation.session_id,
                        <<"transaction_id">> => Tx#transaction.id,
                        <<"actual_charge">> => ChargeF,
                        <<"refund_amount">> => max(0.0, round4(Hold#reservation.reserved_amount - ChargeF)),
                        <<"available_balance">> => Updated#account.balance_available,
                        <<"reserved_balance">> => Updated#account.balance_reserved,
                        <<"consumed_balance">> => Updated#account.balance_consumed,
                        <<"currency">> => Updated#account.currency
                    }}, NewState}
            end;
        {{ok, RawCharge}, {error, Reason}} when RawCharge >= 0.0 ->
            {{error, Reason}, State};
        _ ->
            {{error, invalid_charge_amount}, State}
    end.

do_refund(AccountId, SessionId, State) ->
    case find_open_hold(AccountId, SessionId, State) of
        {error, Reason} ->
            {{error, Reason}, State};
        {ok, Account, Hold} ->
            {Updated, NewState} = release_hold(Account, Hold, <<"RELEASED">>, State),
            {{ok, #{
                <<"status">> => <<"RELEASED">>,
                <<"account_id">> => Updated#account.id,
                <<"session_id">> => Hold#reservation.session_id,
                <<"refunded_amount">> => Hold#reservation.reserved_amount,
                <<"available_balance">> => Updated#account.balance_available,
                <<"reserved_balance">> => Updated#account.balance_reserved,
                <<"currency">> => Updated#account.currency
            }}, NewState}
    end.

%% The hold that AccountId may settle or release for this session.
find_open_hold(AccountId, RawSessionId, State) ->
    Found = case normalize_session_id(RawSessionId) of
        {ok, SessionId} -> maps:find(SessionId, State#state.reservations);
        _ -> error
    end,
    case {Found, resolve_account(AccountId, State)} of
        {error, _} -> {error, reservation_not_found};
        {_, {error, not_found}} -> {error, account_not_found};
        {{ok, #reservation{account_id = Owner}}, {ok, #account{id = Id}}} when Owner =/= Id ->
            {error, account_mismatch};
        {{ok, #reservation{status = <<"CONSUMED">>}}, _} -> {error, reservation_already_consumed};
        {{ok, #reservation{status = <<"RELEASED">>}}, _} -> {error, reservation_already_released};
        {{ok, #reservation{status = <<"EXPIRED">>}}, _} -> {error, reservation_expired};
        {{ok, Hold}, {ok, Account}} -> {ok, Account, Hold}
    end.

%% Books the one CHARGE of a leg. A hold pays first, the available balance pays the
%% rest, and whatever is left of the hold goes back to the available balance.
bill_leg(Key, Account, Hold, ChargeF, RefType, Description, State) ->
    Held = case Hold of
        none -> 0.0;
        #reservation{reserved_amount = R} -> R
    end,
    OldAvail = Account#account.balance_available,
    NewAvail = round4(OldAvail + Held - ChargeF),
    AlreadyCharged = find_leg_charge(Key, Account#account.id, State) =/= none,
    if
        AlreadyCharged ->
            {error, already_charged};
        NewAvail < 0.0 ->
            {error, insufficient_balance};
        true ->
            Now = current_iso8601(),
            Updated = Account#account{
                balance_available = NewAvail,
                balance_reserved = round4(Account#account.balance_reserved - Held),
                balance_consumed = round4(Account#account.balance_consumed + ChargeF),
                updated_at = Now
            },
            Tx = #transaction{
                id = generate_id(<<"tx-chg-">>),
                account_id = Account#account.id,
                transaction_type = <<"CHARGE">>,
                amount = 0.0 - ChargeF,
                balance_before = OldAvail,
                balance_after = NewAvail,
                reference_type = RefType,
                reference_id = Key,
                description = Description,
                created_at = Now
            },
            Closed = case Hold of
                none -> none;
                _ -> Hold#reservation{status = <<"CONSUMED">>, consumed_amount = ChargeF}
            end,
            {ok, Tx, Updated, store(Updated, Closed, Tx, State)}
    end.

%% Gives a hold back to the available balance (RELEASED by request, or EXPIRED).
release_hold(Account, Hold, NewStatus, State) ->
    Held = Hold#reservation.reserved_amount,
    OldAvail = Account#account.balance_available,
    NewAvail = round4(OldAvail + Held),
    Now = current_iso8601(),
    Updated = Account#account{
        balance_available = NewAvail,
        balance_reserved = round4(Account#account.balance_reserved - Held),
        updated_at = Now
    },
    Tx = #transaction{
        id = generate_id(<<"tx-rel-">>),
        account_id = Account#account.id,
        transaction_type = <<"RELEASE">>,
        balance_before = OldAvail,
        balance_after = NewAvail,
        reference_type = <<"reservation">>,
        reference_id = Hold#reservation.session_id,
        description = iolist_to_binary(io_lib:format("Reservation hold ~s (~.4f LAB)", [NewStatus, Held])),
        created_at = Now
    },
    {Updated, store(Updated, Hold#reservation{status = NewStatus}, Tx, State)}.

store(Account, Hold, Tx, State) ->
    Reservations = case Hold of
        none -> State#state.reservations;
        #reservation{session_id = Key} -> maps:put(Key, Hold, State#state.reservations)
    end,
    State#state{
        accounts = maps:put(Account#account.id, Account, State#state.accounts),
        reservations = Reservations,
        transactions = [Tx | State#state.transactions]
    }.

%% Runs before every request, so no answer ever counts a hold that is past its time.
expire_holds(State) ->
    Now = erlang:system_time(second),
    Due = [H || #reservation{status = <<"ACTIVE">>, expires_at = At} = H <- maps:values(State#state.reservations),
                At =< Now],
    lists:foldl(fun(Hold, Acc) ->
        Account = maps:get(Hold#reservation.account_id, Acc#state.accounts),
        {_, NewAcc} = release_hold(Account, Hold, <<"EXPIRED">>, Acc),
        NewAcc
    end, State, Due).

%%--------------------------------------------------------------------
%% Charge events: one request bills one leg (docs/charging/charging-rules.md)
%%--------------------------------------------------------------------

%% Idempotency key of a leg. '#' cannot appear in a SIP Call-ID, so the key of a
%% terminating leg never equals the Call-ID of another call.
-spec leg_key(term(), term()) -> {ok, binary()} | {error, atom()}.
leg_key(RawSessionId, Leg) ->
    case normalize_session_id(RawSessionId) of
        missing -> {error, missing_session_id};
        invalid -> {error, invalid_session_id};
        {ok, SessionId} ->
            case binary:match(SessionId, ?TERMINATING_SUFFIX) of
                nomatch when Leg =:= <<"originating">>; Leg =:= undefined; Leg =:= null -> {ok, SessionId};
                nomatch when Leg =:= <<"terminating">> -> {ok, <<SessionId/binary, ?TERMINATING_SUFFIX/binary>>};
                nomatch -> {error, invalid_leg};
                _ -> {error, invalid_session_id}
            end
    end.

do_charge_call(CallMap, State) when is_map(CallMap) ->
    RawSession = first_present([<<"session_id">>, <<"call_id">>], CallMap),
    AccountQuery = first_present([<<"account_id">>], CallMap),
    case {leg_key(RawSession, undefined),
          optional_binary(maps:get(<<"caller">>, CallMap, <<>>)),
          optional_binary(maps:get(<<"callee">>, CallMap, <<>>))} of
        {{error, Reason}, _, _} ->
            {{error, Reason}, State};
        {_, invalid, _} ->
            {{error, invalid_caller}, State};
        {_, _, invalid} ->
            {{error, invalid_callee}, State};
        {{ok, SessionId}, {ok, CallerUri}, {ok, CalleeUri}} ->
            Caller = resolve_party(CallerUri, State),
            Callee = resolve_party(CalleeUri, State),
            Leg = call_leg(CallMap, AccountQuery, Caller, Callee, State),
            case leg_key(SessionId, Leg) of
                {error, Reason} ->
                    {{error, Reason}, State};
                {ok, Key} ->
                    Payer = resolve_payer(Leg, AccountQuery, Caller, Callee, State),
                    %% A replay is answered from the original CHARGE entry, so it never
                    %% depends on the replayed request resolving to an account.
                    PayerId = case Payer of
                        {ok, #account{id = Id}} -> Id;
                        _ -> none
                    end,
                    case find_leg_charge(Key, PayerId, State) of
                        {ok, PrevTx} ->
                            {{ok, existing_charge_result(SessionId, Leg, PrevTx, State)}, State};
                        none ->
                            charge_new_leg(SessionId, Leg, Key, Payer, CallMap, State)
                    end
            end
    end.

%% none = not named in the request, unknown = named but not one of our subscribers
resolve_party(<<>>, _State) -> none;
resolve_party(Uri, State) ->
    case resolve_account(Uri, State) of
        {ok, Account} -> {ok, Account};
        {error, not_found} -> unknown
    end.

%% Only a voice call has a terminating leg.
call_leg(CallMap, AccountQuery, Caller, Callee, State) ->
    case {service_type(CallMap), first_present([<<"leg">>], CallMap)} of
        {<<"voice">>, undefined} ->
            case resolve_account(AccountQuery, State) of
                {ok, Account} when Callee =:= {ok, Account}, Caller =/= {ok, Account} -> <<"terminating">>;
                _ -> <<"originating">>
            end;
        {<<"voice">>, Leg} -> Leg;
        _ -> <<"originating">>
    end.

%% The caller pays the originating leg and the callee the terminating one. An unknown
%% caller is rejected on both: the recipient is never charged in the caller's place.
resolve_payer(_Leg, _AccountQuery, unknown, _Callee, _State) ->
    {error, account_not_found};
resolve_payer(Leg, AccountQuery, Caller, Callee, State) ->
    Party = case Leg of
        <<"terminating">> -> Callee;
        _ -> Caller
    end,
    case {AccountQuery, Party} of
        {undefined, {ok, Account}} ->
            {ok, Account};
        {undefined, _} ->
            {error, account_not_found};
        _ ->
            case {resolve_account(AccountQuery, State), Party} of
                {{error, not_found}, _} -> {error, account_not_found};
                {{ok, Account}, none} -> {ok, Account};
                {{ok, Account}, {ok, Account}} -> {ok, Account};
                _ -> {error, account_mismatch}
            end
    end.

charge_new_leg(_SessionId, _Leg, _Key, {error, Reason}, _CallMap, State) ->
    {{error, Reason}, State};
charge_new_leg(SessionId, Leg, Key, {ok, Account}, CallMap, State) ->
    ServiceType = service_type(CallMap),
    DNN = maps:get(<<"dnn">>, CallMap, undefined),
    Hold = case maps:find(Key, State#state.reservations) of
        {ok, #reservation{status = <<"ACTIVE">>} = H} -> H;
        _ -> none
    end,
    case parse_units(first_present([<<"duration">>, <<"duration_seconds">>, <<"units">>], CallMap)) of
        {error, Reason} ->
            {{error, Reason}, State};
        _ when Hold =/= none, Hold#reservation.account_id =/= Account#account.id ->
            {{error, account_mismatch}, State};
        {ok, _} when ServiceType =:= <<"data">>, not is_binary(DNN) ->
            {{error, missing_dnn}, State};
        {ok, Units} ->
            HomeRecipient = Leg =:= <<"terminating">> andalso not charging_rating:is_roaming(Account),
            NotActive = Hold =:= none andalso Account#account.status =/= <<"ACTIVE">>,
            if
                HomeRecipient; Units == 0 ->
                    not_charged(SessionId, Leg, Account, Hold, Units, State);
                NotActive ->
                    {{error, account_not_active}, State};
                true ->
                    rate_and_bill(SessionId, Leg, Key, Account, Hold, ServiceType, DNN, Units, State)
            end
    end.

%% Nothing is due: no ledger entry, and a hold taken for the leg is given back.
not_charged(SessionId, Leg, Account, Hold, Units, State) ->
    {Updated, NewState} = case Hold of
        none -> {Account, State};
        _ -> release_hold(Account, Hold, <<"RELEASED">>, State)
    end,
    Explanation = case Units == 0 of
        true -> <<"Not charged: unanswered or zero-length usage">>;
        false -> <<"Not charged: the recipient is in the home network">>
    end,
    {{ok, #{
        <<"status">> => <<"NOT_CHARGED">>,
        <<"session_id">> => SessionId,
        <<"leg">> => Leg,
        <<"account_id">> => Updated#account.id,
        <<"tariff_id">> => <<"NONE">>,
        <<"duration">> => Units,
        <<"total_charge">> => 0.0,
        <<"available_balance">> => Updated#account.balance_available,
        <<"consumed_balance">> => Updated#account.balance_consumed,
        <<"currency">> => Updated#account.currency,
        <<"explanation">> => Explanation
    }}, NewState}.

rate_and_bill(SessionId, Leg, Key, Account, Hold, ServiceType, DNN, Units, State) ->
    TariffDnn = case DNN of undefined -> <<"any">>; _ -> DNN end,
    %% <<"domestic">>: only the payer's own roaming state can make it a roaming charge.
    case charging_rating:rate_usage(Account, <<"domestic">>, ServiceType, TariffDnn, Units, State#state.tariffs) of
        {error, Reason} ->
            {{error, Reason}, State};
        {ok, #rated_event{total_charge = ChargeF} = Rated} ->
            case bill_leg(Key, Account, Hold, ChargeF, <<"rated_call">>, Rated#rated_event.explanation, State) of
                {error, Reason} ->
                    {{error, Reason}, State};
                {ok, Tx, Updated, NewState} ->
                    {{ok, #{
                        <<"status">> => <<"CHARGED">>,
                        <<"transaction_id">> => Tx#transaction.id,
                        <<"account_id">> => Updated#account.id,
                        <<"session_id">> => SessionId,
                        <<"leg">> => Leg,
                        <<"tariff_id">> => Rated#rated_event.tariff_id,
                        <<"destination_type">> => Rated#rated_event.destination_type,
                        <<"service_type">> => ServiceType,
                        <<"duration">> => Units,
                        <<"billable_units">> => Rated#rated_event.billable_units,
                        <<"setup_charge">> => Rated#rated_event.setup_charge,
                        <<"usage_charge">> => Rated#rated_event.usage_charge,
                        <<"total_charge">> => ChargeF,
                        <<"available_balance">> => Updated#account.balance_available,
                        <<"consumed_balance">> => Updated#account.balance_consumed,
                        <<"currency">> => Updated#account.currency,
                        <<"explanation">> => Rated#rated_event.explanation
                    }}, NewState}
            end
    end.

%% Older ledgers stored the incoming charge of a roaming callee under the plain
%% session id, so that entry also counts as this account's terminating leg.
find_leg_charge(Key, PayerId, State) ->
    PlainId = case binary:split(Key, ?TERMINATING_SUFFIX) of
        [SessionId, <<>>] -> SessionId;
        _ -> none
    end,
    find_charge(fun(T) ->
        T#transaction.reference_id =:= Key orelse
        (T#transaction.reference_id =:= PlainId andalso T#transaction.account_id =:= PayerId)
    end, State).

find_charge(Match, State) ->
    case lists:search(fun(T) -> T#transaction.transaction_type =:= <<"CHARGE">> andalso Match(T) end,
                      State#state.transactions) of
        {value, Tx} -> {ok, Tx};
        false -> none
    end.

existing_charge_result(SessionId, Leg, #transaction{} = PrevTx, State) ->
    AccId = PrevTx#transaction.account_id,
    Base = #{
        <<"status">> => <<"EXISTING">>,
        <<"message">> => <<"Leg already charged (idempotent)">>,
        <<"session_id">> => SessionId,
        <<"leg">> => Leg,
        <<"account_id">> => AccId,
        <<"transaction_id">> => PrevTx#transaction.id,
        <<"total_charge">> => abs(PrevTx#transaction.amount)
    },
    case maps:find(AccId, State#state.accounts) of
        {ok, Account} ->
            Base#{
                <<"available_balance">> => Account#account.balance_available,
                <<"consumed_balance">> => Account#account.balance_consumed,
                <<"currency">> => Account#account.currency
            };
        error ->
            Base
    end.

do_topup(AccountId, Amount, Description, ReferenceId, State) ->
    case {safe_to_positive_float(Amount), normalize_reference(ReferenceId)} of
        {{error, _}, _} ->
            {{error, invalid_topup_amount}, State};
        {_, invalid} ->
            {{error, invalid_reference_id}, State};
        {{ok, AmountF}, Ref} ->
            case resolve_account(AccountId, State) of
                {error, not_found} ->
                    {{error, account_not_found}, State};
                {ok, Account} ->
                    %% A reference that was already credited to this account is not credited again
                    ExistingTx = [T || T <- State#state.transactions, Ref =/= none,
                                       T#transaction.account_id =:= Account#account.id,
                                       T#transaction.transaction_type =:= <<"TOPUP">>,
                                       T#transaction.reference_id =:= Ref],
                    case ExistingTx of
                        [PrevTx | _] ->
                            %% Return existing account state without double-crediting
                            logger:info("[charging_server] Idempotent topup detected for account ~s (ref: ~s, tx: ~s)",
                                [Account#account.id, Ref, PrevTx#transaction.id]),
                            {{ok, account_to_map(Account)}, State};
                        [] ->
                            OldAvail = Account#account.balance_available,
                            NewAvail = round4(OldAvail + AmountF),

                            UpdatedAccount = Account#account{
                                balance_available = NewAvail,
                                updated_at = current_iso8601()
                            },

                            TxId = generate_id(<<"tx-topup-">>),
                            StoredRef = case Ref of
                                none -> TxId;
                                _ -> Ref
                            end,
                            Tx = #transaction{
                                id = TxId,
                                account_id = UpdatedAccount#account.id,
                                transaction_type = <<"TOPUP">>,
                                amount = AmountF,
                                balance_before = OldAvail,
                                balance_after = NewAvail,
                                reference_type = <<"manual">>,
                                reference_id = StoredRef,
                                description = Description,
                                created_at = current_iso8601()
                            },

                            NewAccounts = maps:put(UpdatedAccount#account.id, UpdatedAccount, State#state.accounts),
                            NewTxs = [Tx | State#state.transactions],

                            Result = account_to_map(UpdatedAccount),
                            NewState = State#state{
                                accounts = NewAccounts,
                                transactions = NewTxs
                            },
                            {{ok, Result}, NewState}
                    end
            end
    end.

do_get_transactions(AccountId, State) ->
    case resolve_account(AccountId, State) of
        {error, not_found} ->
            {error, account_not_found};
        {ok, Account} ->
            AccTxs = [transaction_to_map(T) || T <- State#state.transactions, T#transaction.account_id =:= Account#account.id],
            {ok, AccTxs}
    end.

do_get_metrics(State) ->
    Accounts = maps:values(State#state.accounts),
    TotalAvail = lists:sum([A#account.balance_available || A <- Accounts]),
    TotalRes = lists:sum([A#account.balance_reserved || A <- Accounts]),
    TotalCons = lists:sum([A#account.balance_consumed || A <- Accounts]),
    UptimeSec = erlang:system_time(second) - State#state.start_time,
    
    #{
        <<"service">> => <<"charging-erlang">>,
        <<"status">> => <<"HEALTHY">>,
        <<"uptime_seconds">> => UptimeSec,
        <<"active_accounts_count">> => length(Accounts),
        <<"total_available_balance">> => round4(TotalAvail),
        <<"total_reserved_balance">> => round4(TotalRes),
        <<"total_revenue_charged">> => round4(TotalCons),
        <<"total_transactions_count">> => length(State#state.transactions),
        <<"operations_breakdown">> => State#state.operation_counters
    }.

%% Resolves by ID, SIP URI, IMSI, MSISDN, or common aliases
resolve_account(Query, State) when is_binary(Query) ->
    case maps:find(Query, State#state.accounts) of
        {ok, Acc} -> {ok, Acc};
        error ->
            Matches = [A || A <- maps:values(State#state.accounts),
                            A#account.id =:= Query orelse
                            A#account.sip_uri =:= Query orelse
                            A#account.imsi =:= Query orelse
                            A#account.msisdn =:= Query orelse
                            <<"sip:", (A#account.imsi)/binary, "@ims.lab">> =:= Query orelse
                            (Query =:= <<"1">> andalso A#account.id =:= <<"acc-ue1">>) orelse
                            (Query =:= <<"2">> andalso A#account.id =:= <<"acc-ue2">>) orelse
                            (Query =:= <<"3">> andalso A#account.id =:= <<"acc-ue3">>) orelse
                            (Query =:= <<"ue1">> andalso A#account.id =:= <<"acc-ue1">>) orelse
                            (Query =:= <<"ue2">> andalso A#account.id =:= <<"acc-ue2">>) orelse
                            (Query =:= <<"ue3">> andalso A#account.id =:= <<"acc-ue3">>)
                      ],
            case Matches of
                [Single | _] -> {ok, Single};
                [] -> {error, not_found}
            end
    end;
resolve_account(Query, State) when is_list(Query) ->
    resolve_account(list_to_binary(Query), State);
resolve_account(Query, State) when is_integer(Query) ->
    resolve_account(integer_to_binary(Query), State);
resolve_account(_, _) ->
    {error, not_found}.

inc_op(OpName, #state{operation_counters = Ops} = State) ->
    NewCount = maps:get(OpName, Ops, 0) + 1,
    State#state{operation_counters = maps:put(OpName, NewCount, Ops)}.

account_to_map(#account{} = A) ->
    ServingPlmn = case A#account.serving_plmn of
        undefined -> null;
        S -> S
    end,
    #{
        <<"account_id">> => A#account.id,
        <<"name">> => A#account.name,
        <<"imsi">> => A#account.imsi,
        <<"msisdn">> => A#account.msisdn,
        <<"sip_uri">> => A#account.sip_uri,
        <<"plmn">> => A#account.plmn,
        <<"serving_plmn">> => ServingPlmn,
        <<"rate_plan">> => A#account.rate_plan,
        <<"balance_available">> => A#account.balance_available,
        <<"balance_reserved">> => A#account.balance_reserved,
        <<"balance_consumed">> => A#account.balance_consumed,
        <<"currency">> => A#account.currency,
        <<"status">> => A#account.status,
        <<"created_at">> => A#account.created_at,
        <<"updated_at">> => A#account.updated_at
    }.

tariff_to_map(#tariff{} = T) ->
    #{
        <<"tariff_id">> => T#tariff.id,
        <<"rate_plan_id">> => T#tariff.rate_plan_id,
        <<"service_type">> => T#tariff.service_type,
        <<"destination_type">> => T#tariff.destination_type,
        <<"dnn">> => T#tariff.dnn,
        <<"setup_charge">> => T#tariff.setup_charge,
        <<"unit_rate">> => T#tariff.unit_rate,
        <<"unit_size">> => T#tariff.unit_size,
        <<"min_units">> => T#tariff.min_units,
        <<"granularity_units">> => T#tariff.granularity_units,
        <<"rounding_policy">> => T#tariff.rounding_policy
    }.

transaction_to_map(#transaction{} = T) ->
    #{
        <<"transaction_id">> => T#transaction.id,
        <<"account_id">> => T#transaction.account_id,
        <<"transaction_type">> => T#transaction.transaction_type,
        <<"amount">> => T#transaction.amount,
        <<"balance_before">> => T#transaction.balance_before,
        <<"balance_after">> => T#transaction.balance_after,
        <<"reference_type">> => T#transaction.reference_type,
        <<"reference_id">> => T#transaction.reference_id,
        <<"description">> => T#transaction.description,
        <<"created_at">> => T#transaction.created_at
    }.

service_type(Map) ->
    case first_present([<<"service_type">>], Map) of
        undefined -> <<"voice">>;
        ServiceType -> ServiceType
    end.

%% Returns the value of the first key that is present with a non-null value.
first_present([], _Map) ->
    undefined;
first_present([Key | Rest], Map) ->
    case maps:get(Key, Map, undefined) of
        undefined -> first_present(Rest, Map);
        null -> first_present(Rest, Map);
        Value -> Value
    end.

%% Session / Call-ID used as the idempotency key; JSON numbers are accepted and
%% normalised to binaries so the ledger only ever stores binary reference ids.
normalize_session_id(undefined) -> missing;
normalize_session_id(<<>>) -> missing;
normalize_session_id(B) when is_binary(B) -> {ok, B};
normalize_session_id(I) when is_integer(I) -> {ok, integer_to_binary(I)};
normalize_session_id(_) -> invalid.

%% Top-up reference: 123 and <<"123">> are the same one. The names that mark the
%% opening balance would match the seed entry, so they are refused.
normalize_reference(Ref) when Ref =:= undefined; Ref =:= null; Ref =:= <<>> -> none;
normalize_reference(Ref) when Ref =:= <<"init">>; Ref =:= <<"initial_seed">> -> invalid;
normalize_reference(Ref) when is_binary(Ref) -> Ref;
normalize_reference(Ref) when is_integer(Ref) -> integer_to_binary(Ref);
normalize_reference(_) -> invalid.

optional_binary(B) when is_binary(B) -> {ok, B};
optional_binary(null) -> {ok, <<>>};
optional_binary(undefined) -> {ok, <<>>};
optional_binary(_) -> invalid.

%% Usage quantity (seconds or bytes). Missing, non-numeric, non-finite and
%% negative values are rejected instead of being silently charged.
parse_units(undefined) ->
    {error, missing_duration};
parse_units(Raw) ->
    case safe_to_float(Raw) of
        {ok, F} when F >= 0.0 -> {ok, F};
        _ -> {error, invalid_units}
    end.

safe_to_positive_float(Val) ->
    case safe_to_float(Val) of
        {ok, F} when F > 0.0 ->
            {ok, round4(F)};
        _ ->
            {error, invalid_amount}
    end.

%% A number, or text holding a plain decimal, up to MAX_QUANTITY. Larger numbers lose precision.
safe_to_float(N) when is_number(N), abs(N) =< ?MAX_QUANTITY -> {ok, float(N)};
safe_to_float(N) when is_number(N) -> {error, out_of_range};
safe_to_float(B) when is_binary(B) ->
    Trimmed = string:trim(B),
    case catch binary_to_float(Trimmed) of
        F when is_float(F) ->
            safe_to_float(F);
        _ ->
            case catch binary_to_integer(Trimmed) of
                I when is_integer(I) -> safe_to_float(I);
                _ -> {error, not_numeric}
            end
    end;
safe_to_float(_) ->
    {error, invalid_type}.

to_float(Val) ->
    case safe_to_float(Val) of
        {ok, F} -> F;
        {error, _} -> 0.0
    end.

round4(Float) ->
    round(Float * 10000.0) / 10000.0.

generate_id(Prefix) ->
    %% The start time keeps IDs unique across restarts of a persistent ledger
    Boot = integer_to_binary(erlang:system_info(start_time) + erlang:time_offset(), 36),
    Unique = integer_to_binary(erlang:unique_integer([positive, monotonic])),
    <<Prefix/binary, Boot/binary, "-", Unique/binary>>.

current_iso8601() ->
    {{Y, M, D}, {H, MM, S}} = calendar:universal_time(),
    iolist_to_binary(io_lib:format("~4..0B-~2..0B-~2..0BT~2..0B:~2..0B:~2..0BZ", [Y, M, D, H, MM, S])).
