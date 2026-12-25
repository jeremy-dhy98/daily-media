# Student Grade Book (Beginner project) - code up to Part 4 of 4

# ===== RECAP: built in Part 1 =====
# Student Grade Book - Part 1: dictionary of scores and an average() function
gradebook = {
    "Amina": [88, 92, 79],
    "Brian": [65, 70, 58],
    "Chloe": [95, 98, 91],
}

def average(scores):
    return sum(scores) / len(scores)

for student, scores in gradebook.items():
    print(f"{student:<6} average: {average(scores):.1f}")

# ===== RECAP: built in Part 2 =====
# Student Grade Book - Part 2: letter grades
def letter_grade(avg):
    if avg >= 90:
        return "A"
    elif avg >= 80:
        return "B"
    elif avg >= 70:
        return "C"
    elif avg >= 60:
        return "D"
    else:
        return "F"

print("\nReport card")
for student, scores in gradebook.items():
    avg = average(scores)
    print(f"{student:<6} {avg:>5.1f}  grade {letter_grade(avg)}")

# ===== RECAP: built in Part 3 =====
# Student Grade Book - Part 3: ranking
def get_average(item):
    student, scores = item
    return average(scores)

ranking = sorted(gradebook.items(), key=get_average, reverse=True)

print("\nClass ranking")
for position, (student, scores) in enumerate(ranking, start=1):
    print(f"{position}. {student:<6} {average(scores):.1f}")

top_student = ranking[0][0]
all_scores = []
for scores in gradebook.values():
    all_scores.extend(scores)
print(f"Top student: {top_student}")
print(f"Class average: {average(all_scores):.1f}")

# ===== NEW IN PART 4 (today's code) =====
# Student Grade Book - Part 4: add scores and remove students
def add_score(gradebook, student, score):
    gradebook.setdefault(student, []).append(score)

add_score(gradebook, "Daniel", 74)     # new student created automatically
add_score(gradebook, "Brian", 81)      # existing student gets another score

removed = gradebook.pop("Chloe", None) # None if the student does not exist
print(f"\nRemoved Chloe: {removed}")

print("\nFinal summary")
for student, scores in gradebook.items():
    avg = average(scores)
    print(f"{student:<6} scores={scores}  avg={avg:.1f}  grade {letter_grade(avg)}")
