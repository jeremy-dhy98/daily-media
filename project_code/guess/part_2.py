# Number Guessing Game (Beginner project) - code up to Part 2 of 4

# ===== RECAP: built in Part 1 =====
# Number Guessing Game - Part 1: secret number and one guess
import random

random.seed(2026)                       # makes this demo repeatable
secret_number = random.randint(1, 20)   # computer picks a number from 1 to 20

guess = 10                              # simulated: int(input("Your guess: "))

if guess == secret_number:
    print("Correct!")
elif guess < secret_number:
    print("Too low")
else:
    print("Too high")

print(f"(The secret number was {secret_number})")

# ===== NEW IN PART 2 (today's code) =====
# Number Guessing Game - Part 2: loop until the player wins
simulated_guesses = [10, 15, 12, 11, 7]   # replace with input() later
secret_number = random.randint(1, 20)           # a fresh secret for round 1

round1_attempts = 0
guess_index = 0
won = False

while not won and guess_index < len(simulated_guesses):
    guess = simulated_guesses[guess_index]
    guess_index += 1
    round1_attempts += 1

    if guess == secret_number:
        print(f"Guess {round1_attempts}: {guess} -> Correct!")
        won = True
    elif guess < secret_number:
        print(f"Guess {round1_attempts}: {guess} -> Too low")
    else:
        print(f"Guess {round1_attempts}: {guess} -> Too high")

print(f"Round 1 finished in {round1_attempts} attempt(s).")
