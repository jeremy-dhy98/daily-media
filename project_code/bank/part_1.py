# Bank Account (OOP project) - code up to Part 1 of 5

# ===== NEW IN PART 1 (all of today's code) =====
# Bank Account - Part 1: the BankAccount class
class BankAccount:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self.balance = balance

    def deposit(self, amount):
        self.balance += amount
        return self.balance

account = BankAccount("Amina", 100)
account.deposit(50)
print(f"{account.owner} has {account.balance}")
