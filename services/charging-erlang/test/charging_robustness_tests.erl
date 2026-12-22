%%%-------------------------------------------------------------------
%%% @doc charging_robustness_tests
%%% Regression tests for malformed charging requests. The ledger is held in
%%% charging_server's process state, so any request that crashed the process
%%% used to make the supervisor re-seed every account (all balances and
%%% transactions lost). Each test asserts the error *and* that the process and
%%% its balances survived.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_robustness_tests).
-include_lib("eunit/include/eunit.hrl").

robustness_test_() ->
    {setup,
     fun() ->
         application:ensure_all_started(inets),
         application:ensure_all_started(charging_service),
         ok
     end,
     fun(_) -> charging_server:reset_state() end,
     {foreach,
      fun() ->
          ok = charging_server:reset_state(),
          %% Move every account away from its seed balance so a silent
          %% re-seed (process restart) would be detected by the assertions.
          {ok, _} = charging_server:topup(<<"acc-ue1">>, 100.0, <<"robustness">>, <<"ROB-SEED-1">>),
          whereis(charging_server)
      end,
      fun(_) -> ok end,
      [
       fun replay_with_unknown_account_is_idempotent/1,
       fun quote_with_string_or_invalid_units/1,
       fun charge_call_with_non_binary_callee/1,
       fun consume_with_non_numeric_charge/1,
       fun charge_call_requires_valid_duration/1,
       fun integer_session_id_is_normalised/1,
       fun unexpected_exception_preserves_ledger/1,
       fun http_invalid_inputs_return_4xx/1
      ]}}.

balance(AccountId) ->
    {ok, Acc} = charging_server:get_balance(AccountId),
    maps:get(<<"balance_available">>, Acc).

survived(Pid) ->
    [?_assertEqual(Pid, whereis(charging_server)),
     ?_assertEqual(150.0, balance(<<"acc-ue1">>))].

replay_with_unknown_account_is_idempotent(Pid) ->
    {ok, First} = charging_server:charge_call(#{
        <<"session_id">> => <<"rob-call-1">>, <<"account_id">> => <<"acc-ue2">>,
        <<"duration">> => 10}),
    %% Replay of the same Call-ID with an account that does not resolve used to
    %% badmatch inside the gen_server.
    Replay = charging_server:charge_call(#{
        <<"session_id">> => <<"rob-call-1">>, <<"account_id">> => <<"acc-nope">>}),
    {ok, Existing} = Replay,
    {ok, Report} = charging_server:reconcile(),
    [?_assertEqual(<<"CHARGED">>, maps:get(<<"status">>, First)),
     ?_assertEqual(<<"EXISTING">>, maps:get(<<"status">>, Existing)),
     %% The replay reports the account and charge of the original transaction.
     ?_assertEqual(<<"acc-ue2">>, maps:get(<<"account_id">>, Existing)),
     ?_assertEqual(maps:get(<<"transaction_id">>, First), maps:get(<<"transaction_id">>, Existing)),
     ?_assertEqual(maps:get(<<"total_charge">>, First), maps:get(<<"total_charge">>, Existing)),
     ?_assertEqual(24.75, balance(<<"acc-ue2">>)),
     ?_assertEqual(<<"PASS">>, maps:get(<<"status">>, Report))
     | survived(Pid)].

quote_with_string_or_invalid_units(Pid) ->
    {ok, Q} = charging_server:quote_rate(<<"acc-ue1">>, <<"domestic">>, <<"voice">>, <<"any">>, <<"60">>),
    [?_assertEqual(1.25, maps:get(<<"total_charge">>, Q)),
     ?_assertEqual({error, invalid_units},
                   charging_server:quote_rate(<<"acc-ue1">>, <<"domestic">>, <<"voice">>, <<"any">>, <<"abc">>)),
     ?_assertEqual({error, invalid_units},
                   charging_server:quote_rate(<<"acc-ue1">>, <<"domestic">>, <<"voice">>, <<"any">>, null)),
     ?_assertEqual({error, invalid_units},
                   charging_server:quote_rate(<<"acc-ue1">>, <<"domestic">>, <<"voice">>, <<"any">>, -5)),
     ?_assertEqual({error, invalid_units},
                   charging_server:quote_rate(<<"acc-ue1">>, <<"domestic">>, <<"voice">>, <<"any">>, [1, 2]))
     | survived(Pid)].

charge_call_with_non_binary_callee(Pid) ->
    R = charging_server:charge_call(#{<<"session_id">> => <<"rob-call-2">>, <<"callee">> => 42,
                                      <<"duration">> => 10}),
    {ok, Txs} = charging_server:get_transactions(<<"acc-ue1">>),
    [?_assertEqual({error, invalid_callee}, R),
     ?_assertEqual({error, invalid_caller},
                   charging_server:charge_call(#{<<"session_id">> => <<"rob-call-3">>,
                                                 <<"caller">> => #{}, <<"duration">> => 10})),
     ?_assertNot(lists:any(fun(T) -> maps:get(<<"reference_id">>, T) =:= <<"rob-call-2">> end, Txs))
     | survived(Pid)].

consume_with_non_numeric_charge(Pid) ->
    {ok, _} = charging_server:reserve(<<"acc-ue1">>, <<"rob-res-1">>, <<"voice">>, 5.0),
    Bad = charging_server:consume(<<"acc-ue1">>, <<"rob-res-1">>, <<"abc">>),
    Neg = charging_server:consume(<<"acc-ue1">>, <<"rob-res-1">>, -1.0),
    %% The reservation must still be ACTIVE: a valid consume afterwards succeeds.
    {ok, Good} = charging_server:consume(<<"acc-ue1">>, <<"rob-res-1">>, 2.0),
    {ok, Report} = charging_server:reconcile(),
    [?_assertEqual({error, invalid_charge_amount}, Bad),
     ?_assertEqual({error, invalid_charge_amount}, Neg),
     ?_assertEqual(2.0, maps:get(<<"actual_charge">>, Good)),
     ?_assertEqual(3.0, maps:get(<<"refund_amount">>, Good)),
     ?_assertEqual(148.0, balance(<<"acc-ue1">>)),
     ?_assertEqual(<<"PASS">>, maps:get(<<"status">>, Report)),
     ?_assertEqual(Pid, whereis(charging_server))].

charge_call_requires_valid_duration(Pid) ->
    Base = #{<<"account_id">> => <<"acc-ue1">>},
    [?_assertEqual({error, missing_duration},
                   charging_server:charge_call(Base#{<<"session_id">> => <<"rob-d-1">>})),
     ?_assertEqual({error, missing_duration},
                   charging_server:charge_call(Base#{<<"session_id">> => <<"rob-d-2">>, <<"duration">> => null})),
     ?_assertEqual({error, invalid_units},
                   charging_server:charge_call(Base#{<<"session_id">> => <<"rob-d-3">>, <<"duration">> => -500})),
     ?_assertEqual({error, invalid_units},
                   charging_server:charge_call(Base#{<<"session_id">> => <<"rob-d-4">>, <<"duration">> => <<"ten">>})),
     ?_assertEqual({error, missing_session_id},
                   charging_server:charge_call(Base#{<<"session_id">> => <<>>, <<"duration">> => 5})),
     ?_assertEqual({error, invalid_session_id},
                   charging_server:charge_call(Base#{<<"session_id">> => [1], <<"duration">> => 5}))
     | survived(Pid)].

integer_session_id_is_normalised(Pid) ->
    {ok, A} = charging_server:charge_call(#{<<"session_id">> => 77, <<"account_id">> => <<"acc-ue1">>,
                                            <<"duration">> => 5}),
    {ok, B} = charging_server:charge_call(#{<<"session_id">> => 77, <<"account_id">> => <<"acc-ue1">>,
                                            <<"duration">> => 5}),
    {ok, C} = charging_server:charge_call(#{<<"session_id">> => 78, <<"account_id">> => <<"acc-ue2">>,
                                            <<"duration">> => 5}),
    {ok, Report} = charging_server:reconcile(),
    [?_assertEqual(<<"77">>, maps:get(<<"session_id">>, A)),
     ?_assertEqual(<<"EXISTING">>, maps:get(<<"status">>, B)),
     ?_assertEqual(<<"CHARGED">>, maps:get(<<"status">>, C)),
     ?_assertEqual(<<"PASS">>, maps:get(<<"status">>, Report)),
     ?_assertEqual(149.85, balance(<<"acc-ue1">>)),
     ?_assertEqual(Pid, whereis(charging_server))].

unexpected_exception_preserves_ledger(Pid) ->
    %% Bypass the public API guard to force a function_clause inside the server.
    R = gen_server:call(charging_server, {charge_call, not_a_map}),
    [?_assertEqual({error, internal_error}, R)
     | survived(Pid)].

http_invalid_inputs_return_4xx(Pid) ->
    Post = fun(Path, Body) ->
        {ok, {{_, Code, _}, _, Resp}} = httpc:request(post,
            {"http://127.0.0.1:8085" ++ Path, [], "application/json", Body}, [], []),
        {Code, jsx:decode(list_to_binary(Resp), [return_maps])}
    end,
    {QCode, _} = Post("/v1/rating/quote", "{\"account_id\":\"acc-ue1\",\"duration\":\"abc\"}"),
    {ECode, EBody} = Post("/v1/charging/events", "{\"account_id\":\"acc-ue1\",\"session_id\":\"rob-http-1\"}"),
    {CCode, _} = Post("/v1/charging/events",
                      "{\"session_id\":\"rob-http-2\",\"callee\":42,\"duration\":5}"),
    [?_assertEqual(400, QCode),
     ?_assertEqual(400, ECode),
     ?_assertEqual(<<"Missing required field: duration">>, maps:get(<<"message">>, EBody)),
     ?_assertEqual(400, CCode)
     | survived(Pid)].
