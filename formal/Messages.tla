------------------------------ MODULE Messages ------------------------------
(* What may happen to reels shared with the bot, and the rules that must always hold.
   Meta may deliver a message several times or never. The bot can stop at any moment and loses its memory (inbox, pending, pc),
   but not its database (key, job, marked, polled). Polling sees a shared reel, but not its link. *)
EXTENDS Naturals
CONSTANTS Msgs, MaxDeliveries, MaxCrashes,
          SaveTogether,       \* FALSE plants a bug: "seen" and the job are saved separately
          LookBeforeResend    \* FALSE plants a bug: after a restart, send again without checking the chat
VARIABLES sent, hooks, inbox, pending, key, polled, job, marked, pc, answers, asked, crashes
vars == <<sent, hooks, inbox, pending, key, polled, job, marked, pc, answers, asked, crashes>>

Init == /\ sent = {} /\ inbox = {} /\ pending = {} /\ key = {} /\ polled = {} /\ marked = {} /\ asked = {}
        /\ hooks = [m \in Msgs |-> 0] /\ answers = [m \in Msgs |-> 0]
        /\ job = [m \in Msgs |-> "none"] /\ pc = [m \in Msgs |-> "idle"] /\ crashes = 0

Send(m) == /\ m \notin sent /\ sent' = sent \cup {m}
           /\ UNCHANGED <<hooks, inbox, pending, key, polled, job, marked, pc, answers, asked, crashes>>

Deliver(m) == /\ m \in sent /\ m \notin inbox /\ hooks[m] < MaxDeliveries
              /\ hooks' = [hooks EXCEPT ![m] = @ + 1] /\ inbox' = inbox \cup {m}
              /\ UNCHANGED <<sent, pending, key, polled, job, marked, pc, answers, asked, crashes>>

Intake(m) == /\ m \in inbox /\ inbox' = inbox \ {m}
             /\ IF m \in key THEN UNCHANGED <<key, job, pending>>
                ELSE /\ key' = key \cup {m}
                     /\ IF SaveTogether THEN job' = [job EXCEPT ![m] = "new"] /\ UNCHANGED pending
                                        ELSE pending' = pending \cup {m} /\ UNCHANGED job
             /\ UNCHANGED <<sent, hooks, polled, marked, pc, answers, asked, crashes>>

SaveJob(m) == /\ m \in pending /\ pending' = pending \ {m} /\ job' = [job EXCEPT ![m] = "new"]
              /\ UNCHANGED <<sent, hooks, inbox, key, polled, marked, pc, answers, asked, crashes>>

\* Polling: if Meta hasn't delivered this one, ask the owner to paste the link.
Poll(m) == /\ m \in sent /\ m \notin polled /\ polled' = polled \cup {m}
           /\ asked' = IF m \in key THEN asked ELSE asked \cup {m}
           /\ UNCHANGED <<sent, hooks, inbox, pending, key, job, marked, pc, answers, crashes>>

Work(m) == /\ job[m] = "new" /\ job' = [job EXCEPT ![m] = "answered"]
           /\ UNCHANGED <<sent, hooks, inbox, pending, key, polled, marked, pc, answers, asked, crashes>>

\* Note in the database that we are about to send. If that note is already there, we were stopped last time.
Begin(m) == /\ job[m] = "answered" /\ pc[m] = "idle"
            /\ IF m \in marked /\ LookBeforeResend /\ answers[m] > 0
               THEN job' = [job EXCEPT ![m] = "done"] /\ UNCHANGED <<marked, pc>>
               ELSE marked' = marked \cup {m} /\ pc' = [pc EXCEPT ![m] = "sending"] /\ UNCHANGED job
            /\ UNCHANGED <<sent, hooks, inbox, pending, key, polled, answers, asked, crashes>>

Reach(m) == /\ pc[m] = "sending" /\ pc' = [pc EXCEPT ![m] = "sent"] /\ answers' = [answers EXCEPT ![m] = @ + 1]
            /\ UNCHANGED <<sent, hooks, inbox, pending, key, polled, job, marked, asked, crashes>>

Finish(m) == /\ pc[m] = "sent" /\ pc' = [pc EXCEPT ![m] = "idle"] /\ job' = [job EXCEPT ![m] = "done"]
             /\ UNCHANGED <<sent, hooks, inbox, pending, key, polled, marked, answers, asked, crashes>>

Crash == /\ crashes < MaxCrashes /\ crashes' = crashes + 1
         /\ inbox' = {} /\ pending' = {} /\ pc' = [m \in Msgs |-> "idle"]
         /\ UNCHANGED <<sent, hooks, key, polled, job, marked, answers, asked>>

Bot(m) == Intake(m) \/ SaveJob(m) \/ Poll(m) \/ Work(m) \/ Begin(m) \/ Reach(m) \/ Finish(m)
Next == Crash \/ \E m \in Msgs : Send(m) \/ Deliver(m) \/ Bot(m)
Spec == Init /\ [][Next]_vars /\ \A m \in Msgs : WF_vars(Bot(m))

---------------------------------------------------------------------------
\* The rules
AnsweredOnce == \A m \in Msgs : answers[m] <= 1
NeverLost    == \A m \in Msgs : (m \in sent) ~> (answers[m] = 1 \/ m \in asked)
=============================================================================
