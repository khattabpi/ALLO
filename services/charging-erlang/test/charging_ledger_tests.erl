%% Ledger persistence: restart, crash, corruption and write failure.
-module(charging_ledger_tests).
-include_lib("eunit/include/eunit.hrl").

ledger_test_() ->
    {foreach,
     fun() ->
         application:stop(charging_service),
         Dir = filename:join("/tmp", "allo-ledger-" ++ os:getpid() ++ "-" ++
                             integer_to_list(erlang:unique_integer([positive]))),
         File = filename:join(Dir, "ledger"),
         os:putenv("CHARGING_LEDGER_FILE", File),
         {ok, _} = application:ensure_all_started(charging_service),
         File
     end,
     fun(File) ->
         application:stop(charging_service),
         os:unsetenv("CHARGING_LEDGER_FILE"),
         file:change_mode(filename:dirname(File), 8#700),
         [file:delete(File ++ E) || E <- ["", ".tmp"]],
         file:del_dir(filename:dirname(File))
     end,
     [fun survives_restart_and_crash/1, fun corrupt_ledger_is_not_reseeded/1,
      fun failed_write_is_not_acknowledged/1]}.

balance() ->
    {ok, B} = charging_server:get_balance(<<"acc-ue1">>),
    maps:get(<<"balance_available">>, B).

survives_restart_and_crash(_) ->
    fun() ->
        Before = balance(),
        {ok, _} = charging_server:topup(<<"acc-ue1">>, 7.5, <<"t">>, <<"REF-1">>),
        {ok, Tx1} = charging_server:get_transactions(<<"acc-ue1">>),
        ok = application:stop(charging_service),
        ok = application:start(charging_service),
        ?assertEqual(Before + 7.5, balance()),
        {ok, _} = charging_server:topup(<<"acc-ue1">>, 7.5, <<"t">>, <<"REF-1">>),
        ?assertEqual(Before + 7.5, balance()),
        ?assertEqual({ok, Tx1}, charging_server:get_transactions(<<"acc-ue1">>)),
        charging_server:crash_worker(),
        timer:sleep(300),
        ?assertEqual(Before + 7.5, balance()),
        ?assertEqual({error, persistent_ledger}, charging_server:reset_state()),
        {ok, R} = charging_server:reconcile(),
        ?assertEqual(<<"PASS">>, maps:get(<<"status">>, R))
    end.

corrupt_ledger_is_not_reseeded(File) ->
    fun() ->
        {ok, _} = charging_server:topup(<<"acc-ue1">>, 1.0, <<"t">>),
        ok = application:stop(charging_service),
        {ok, Good} = file:read_file(File),
        Bad = binary:part(Good, 0, byte_size(Good) - 20),
        ok = file:write_file(File, Bad),
        ?assertMatch({error, _}, application:start(charging_service)),
        ?assertEqual({ok, Bad}, file:read_file(File))
    end.

failed_write_is_not_acknowledged(File) ->
    fun() ->
        {ok, _} = charging_server:topup(<<"acc-ue1">>, 1.0, <<"t">>),
        Before = balance(),
        ok = file:change_mode(filename:dirname(File), 8#500),
        ?assertEqual({error, internal_error}, charging_server:topup(<<"acc-ue1">>, 5.0, <<"t">>)),
        ?assertEqual(Before, balance())
    end.
