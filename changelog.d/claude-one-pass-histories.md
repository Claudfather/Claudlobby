### Fixed — the list of waiting approvals stays fast on a computer with a long record

Listing approvals walked the computer's whole record once for each approval. With 100 approvals and 100,000
records that took 4.6 seconds, and with more of either the answer a website reads could run out of time. It is
now one walk for the whole list (0.1 seconds for the same record), and the same for one task's approvals.
